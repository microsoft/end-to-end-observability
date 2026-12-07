# Azure Deployment Plan - Story 92

Status: Deployed

## Current change: Story 93 M6 Midstream compressor

**Producer prerequisite deployed and verified at 2026-09-20T22:40:31Z.**
This is not overall M6 Watch/detection acceptance. The source is idle/drained;
no compressor run or model invocation has started.

The user approved extending this existing producer with genuine synthetic
Midstream compressor telemetry while preserving the pump scenario. No Upstream
observations may be relabeled. The accepted Story 92 deployment below remains the predecessor.

Use the existing subscription, Central US app/resource group, managed identity,
storage, workspace, ingestion path and guarded source-ZIP publishing recipe.
No new infrastructure, roles, access exceptions, capacity or limit increases
except the explicitly bounded Midstream observation-identity count described
below. The original nine surfaces and observation-only consumer access remain.

Author four standalone fictional gas-compressor channels, with no asserted
process connection to the existing liquid pump: suction/discharge pressure (kPa),
power (kW), vibration (index). Preserve all ten existing Midstream identities,
their order, values and context in existing scenarios; append four new identities
and cap only Midstream at fourteen. All other surfaces remain capped at ten.
New compressor degradation leaves the original pump at normal; pump degradation
leaves the compressor normal. Keep detector labels out of observations.

Regenerate fixtures from governed authoring sources, retain provenance, and
prove deterministic output, cross-scenario preservation, recovery, envelope and
size/transport limits. Existing packaged fixtures must not be manually edited.
Validate and freeze exact release bytes before publishing. The replay-version
change requires the existing maintenance-mode barrier, all writers stopped and
drained, immutable verified state archive and conditional transition using the
authorized app-container managed identity. Preserve accounting; no live state
deletion, automatic reset, startup migration or new public endpoint.

Source, Watch Pack and portal acceptance are coordinated in
`agentic-itops\.azure\deployment-plan.md`. Deployment authority for this change
requires fresh azure-validate completion and a populated validation proof; old
Story 92 checks below are history, not authorization for new bytes.

### M6 r1 prepared release

The producer implementation is frozen. Local validation completed 251 tests,
including two-hour delivery, preservation, recovery, bounds and checkout
portability. All 223 governed support hashes match. An isolated copied-kit
rebuild produced 176 byte-identical generated artifacts. The actual unchanged
`agentic-itops` consumer parsed all 1,758 authored observations across every
surface/scenario successfully; this is offline contract proof, not live detection.

Package: `build\m6-release-r1\domains-v2.zip`, 426 entries / 5,981,371 bytes,
SHA `1dc950a641e31eaf5ac3a82b75d506b65487ea9f731997422a928ddd1cfc4818`.
All entries match current source; 20 application/operator Python files parse
under the hosted Python 3.11 syntax contract.
Preparation proof: `build\m6-release-r1\preparation-proof.json`, SHA
`b42117772102d3d2986354998b3b815f6d70722e86f52ec7b2a0cc7f812961b4`.
Old fixture:
`0e32099460b440ee80c1e9da039420febb47cfc05e8776948532fa1cb620ea65`.
New fixture:
`c83d2b61f57ca03c9da29d9f6eae005267fc7636a95efc9479346412f1d2064a`.
The packaged transition CLI remains unchanged, SHA
`b6ded3549478010aa2cd051e1e85b0cd8e6286911cc0fced473030d5f88de0b3`.

Current-target verification found the existing producer plan is **F1 / Free,
capacity 1**, not the historical Story 92 B2 plan size described below.
The first read-only guard failed because it incorrectly assumed that historical
size. Direct plan readback confirmed F1; preserve that actual existing capacity,
with no scaling or cost increase. The producer is a bounded synthetic
demonstration, not a claim of always-on production telemetry or a Free-tier SLA.
The failed guard receipt remains retained; a fresh guard must verify the corrected
current-target pin before delivery.

Read-only live preflight proved the existing authenticated SSH tunnel and
`bash -lc` app-container session can read Blob replay state using the existing
managed identity and perimeter. No environment values/credentials were printed
or copied. At 2026-09-20T21:57:38Z, the source was stopped/drained, with 15,217
global accepted records and 7,320,081 daily bytes. Both temporary tunnels closed.

After fresh azure-validate and azure-deploy gates, the code-only sequence is:
1. Recheck target, exact serving predecessor, idle/drained state, original settings
   and role/network boundaries; retain immutable intent.
2. Enable the existing maintenance barrier; verify it and all writers quiescent.
3. Publish only the frozen ZIP; wait for exact Oryx completion before any restart.
4. Verify the new fixture is served under maintenance. Use the packaged,
   hash-checked transition CLI in the existing login-shell/managed-identity
   context: dry-run first, then the explicitly old-version-bound conditional
   apply with immutable archive and readback.
5. Verify preserved accounting/archive and new idle state, restore the exact
   previous maintenance setting, and verify actual healthy serving. Do not start
   generation until the independently validated Watch deployment is ready.

### Section 7: M6 r1 validation proof

Checks passed at 2026-09-20T22:20:17Z; immutable receipt:
`build\m6-release-r1\validation-proof.json`, SHA
`c12e18cd7d173fd4bb36aad6338a22999c243290ff86e1f71e84908dbd3b0a69`.
The receipt binds the exact package/preparation proof, current-source equality,
251 producer tests, 1,758 actual consumer parses, 176 reproducible artifacts,
223 support hashes, Python 3.11 syntax and all 15 current-target guardrails.
The initial stale-B2 guard failure remains retained; corrected readback pins
the existing F1/Free capacity 1 without changing it.

Commands/results: existing `scripts\package.ps1` passed; the frozen package was
recompared with every current source member. `az account show` confirmed the
approved subscription/tenant. `az bicep build` compiled `infra\main.bicep`,
`infra\readiness.bicep` and `infra\perimeter-association.bicep`; output hashes are
in the receipt. `git diff --exit-code -- infra` confirmed no infrastructure
changes. `az policy assignment list --scope` for the existing producer RG with
`--disable-scope-strict-match` returned zero effective/inherited assignments.
The read-only `inspect-m6-producer.py` verified exact old serving fixture,
completed idle provider deployment, stopped/drained source, keyless storage,
Disabled/Deny/None storage fallback, enforced NSP and sole subscription rule.

Static role review: the unchanged system identity retains resource-scoped Blob
Data Contributor and Monitoring Metrics Publisher; the readiness role uses the
existing workspace scope plus the exact `EnergyObservations_CL` table condition,
not audit access. No new permission or network operation is required. The
workflow must finish before setting plan status to Validated or deploying.

All validation checks pass:
- [x] Core validation: CLI/auth and approved existing target; frozen source-ZIP
  and local/consumer tests; compile unchanged relevant Bicep. ARM deployment
  validation/what-if are not applicable: M6 provisions no infrastructure and
  executes no ARM template deployment; it publishes the exact source package.
- [x] Docker build: not applicable to the existing built-in Python 3.11 host.
- [x] Azure Policy validation at the existing approved resource-group scope,
  including inherited assignments.
- [x] Static role verification: unchanged app identity, Blob state writer,
  DCR publisher and observation-only conditional readiness read.
- [x] Record immutable validation proof.
- [x] Complete all validation checks and set status through azure-validate.

### M6 r1 producer delivery and state-transition proof

Exact source deployment completed under the verified maintenance barrier.
Provider deployment `0699436e-c30a-4d16-9330-4bb0ce77abf3` completed its build at
22:30:15Z and reported RuntimeSuccessful for one instance. Actual serving
reported the new fixture with maintenance enabled and worker disabled. The
authorized app-container session independently verified all 426 expected
package files before running the unchanged transition CLI.

The old-version/ETag/hash-bound dry run was followed by one conditional apply.
An independent read verified the immutable archive, new stopped state and exact
preservation of all accounting fields. Archive key:
`replay-archive-85d0e4d0501b8a65d1ab95f1f841b7cab3a15c2b20feb68e2823ec549385bb74`.
Archive SHA:
`d600c1d7a9845465770b6774d3368682da45c66511413cbcb6e60c115e6027bd`.
Accounting SHA before and after:
`5820eeb0cef50a8bc1e4d9cc3430dc07c5712efa7025f9646bad2cad9a440d61`.
No state or historical evidence was deleted.

The temporary maintenance setting was removed, restoring its original absence;
all other settings and startup command remained unchanged. The tunnel closed.
Final live guardrails passed: F1 capacity 1 preserved, source idle/drained,
new fixture served, keyless storage with enforced NSP and fail-closed fallback.
Live role verification confirmed exactly the existing Blob writer, DCR
publisher, and workspace query role with the observation-only table condition.
The Midstream API exposes both compressor and pump degradation among eight
scenarios. No resources, roles, network exceptions or model calls were added.

Endpoint: https://iot-dv2-us92-0914-app.azurewebsites.net

Sealed prerequisite proof: `build\m6-release-r1\source-deployment-verified.json`,
SHA `d3f47ca98c77bd6eec5009e66b56256b36e5791e4fc3d12d5413ef5c504ec2e8`.
Generation remains stopped until the independently validated Watch-side rollout
and bounded normal/change/recovery acceptance are ready.

All producer stages were individually validated and what-if reviewed after
their predecessors existed, then provisioned successfully. The reviewed ZIP
was published and its hosted nine-surface acceptance run passed.

## Goal and approval

Deploy the four-domain/nine-surface producer into a new resource group, without
Foundry. User approved on 2026-09-14: new target, resource costs and scoped
managed-identity roles; public anonymous portal access; removal of local Foundry
source; one bounded 20-minute synthetic acceptance run including the 10-minute
baseline, followed by stop and drain. Existing Azure environments are out of scope.

## Target and recipe

- Subscription: `643febd3-3170-4110-80f9-fc8980b70a7a`
- Tenant: `d3f0c895-c524-4dde-9e90-422349767d24`
- Region: `centralus`
- Prefix: `iot-dv2-us92-0914`
- Resource group: `iot-dv2-us92-0914-rg`
- Storage: `iotdv2us920914sa`
- Recipe: existing staged Bicep and PowerShell, not AZD
- Hosting: Linux B2 capacity 1, Python 3.11, one Gunicorn worker
- Access: explicitly approved public anonymous portal; keyless, anonymous-disabled
  Storage with enforced NSP; observation-only query role
- Cost: additional B2 approximately USD 25.55/730 hours, plus usage

## Components and resource inventory

One producer app and system-assigned identity, one B2 plan, one Storage account/
blob state container, one workspace/two custom tables, one Direct DCR, one NSP/
profile/subscription inbound rule/Storage association, scoped Blob contributor
and ingestion assignments, one observation-readiness custom role and assignment.
One new resource group. No Foundry, model, Functions, add-on workspace/storage,
or add-on role assignments.

New RG absence and Storage name availability verified before preparing this file.
Current subscription/tenant confirmed; subscription permissions include all
management actions without exclusions. Central US B2 Linux is listed by
App Service. Microsoft.Quota registration was missing; user explicitly approved
registering only that provider before repeating quota checks.

Preparation completed: local Foundry directory and operational integration removed;
73 focused deployment/portability/packaging/readiness tests passed on Python
3.13.15 (target remains 3.11); all producer PowerShell scripts parsed; 223 support
manifest hashes matched. Producer behavior and isolated Bicep path preserved.
Environment configuration contains only Azure and producer sections.
Remaining quota/provider-aware/staged checks must pass at their applicable gates.

## Execution and verification gates

1. Remove approved Foundry source and integration surfaces; preserve producer behavior.
2. Validate changed sources, support integrity, tests, Bicep and producer-only ZIP.
3. Build new candidate and independently review exact SHA-256.
4. Validate/what-if BootstrapResourceGroup, then provision after approval.
5. In dependency order, validate/what-if/provision Plan, ProducerData, ProducerApp,
   Readiness. Dependent stages cannot be validated before predecessors exist.
6. Publish only the reviewed producer ZIP/hash.
7. Confirm live/ready, correct identity/storage/perimeter/roles, nine surfaces and
   absence of Foundry resources in the new group.
8. Run the approved bounded demonstration, verify run-scoped observation baseline
   (nine timestamps and 480-second span per surface within 600-second warmup),
   then stop and drain. Report negative audit-access uncertainty explicitly.
9. Post change/deployment evidence on Story 92; no commit requested.

## Validation proof

Validation was staged, not a claim that one early ARM validation covered all
dependencies. Bootstrap, Plan, ProducerData, ProducerApp and Readiness each passed
their own Validate/WhatIf gates before their Provision call.

- All validation checks pass:
  - Core validation: Azure CLI/auth, Bicep compilation, provider-level validation,
    and what-if for the current stage.
  - Optional lint diagnostics recorded without suppressing them.
  - Azure Policy validation through provider-level validation plus assignment review.
  - Static app-identity roles checked against Blob writes, DCR ingestion and
    observation-only queries.

| Check | Evidence | Result |
|---|---|---|
| Target identity | account show: approved subscription/tenant, interactive user | Pass |
| Management rights | subscription permissions actions `*`, no exclusions | Pass |
| Region/capacity | B2 Central US listed; B2 usage 1 + 1 <= 11 | Pass |
| Storage quota | Central US usage 2 + 1 <= 250 | Pass |
| Source tests | 73 focused deployment/portability/packaging/readiness tests | Pass |
| Support | Verify-Support.ps1: 223 hashes match | Pass |
| Templates | bootstrap, plan, deploy, readiness compiled | Pass with existing Bicep type/linter warnings |
| Package integrity | Independent review: 422 entries, 5,923,001 bytes; 223 support hashes and 171 replay fixtures verified | Approved |
| Producer-only ZIP | No Foundry, Functions, model/dependency artifacts, V1 gateway or prohibited secret/state filenames | Pass |
| Bootstrap validate | Deploy-Kit BootstrapResourceGroup Validate, 2026-09-14T22:14:50Z | Succeeded |
| Bootstrap what-if | Exactly one new RG; no existing resource modification | Pass |

Reviewed package SHA-256:
`3F7DA1EADCC2DF2DBACF06C581AA17A22F38978EDBC30C1148B6CBB9F024BCD5`.
Independent reviewer verdict APPROVE, high confidence for release integrity only.
Public controls are explicitly accepted risk; runtime and provider-stage checks
were subsequently completed as recorded below. Bootstrap workflow checks completed
under azure-validate before provisioning; dependent-stage validation continued
through the producer stage runner.

Additional validation proof, 2026-09-14:

- Core helper `validate-deployment.ps1 -Scope sub -Location centralus -Template
  build\us92-validation\bootstrap-resource-group.bicep -Parameters
  build\us92-validation\bootstrap.parameters.json -Subscription
  643febd3-3170-4110-80f9-fc8980b70a7a`: OVERALL PASS.
  Its textual create counter includes a legend line; actual reviewed what-if is
  one new resource group and no changes to existing resources.
- Applicable policy assignment listing reviewed; current bootstrap provider
  validation passed. Each later stage must independently validate its policy effects.
- `python -m pip wheel --no-deps --no-build-isolation --wheel-dir
  build\us92-validation\wheels . .\support`: both wheels built successfully,
  without dependency installation or isolated build dependency restore.

### Static role assignment verification

Verified from existing producer Bicep and runtime operations:
app system identity -> Storage Blob Data Contributor at the new Storage account;
app identity -> Monitoring Metrics Publisher at the new DCR for ingestion;
app identity -> custom query role at the new workspace with data-read condition
limited to EnergyObservations_CL. No local-development data role is required for
the approved hosted acceptance path. No Foundry identities or grants remain in
the deployment. Effective live roles and table-access behavior are post-deploy gates.

## Safety and rollback

Do not touch existing resource groups. Do not weaken perimeter, Storage or RBAC
to resolve failures. Do not create Foundry resources. No force-push, commit,
resource deletion or destructive state reset is approved. Leave failed resources
and stop for guidance if cleanup would be destructive.

T3 budget: 90 minutes, up to 140 parent tool calls, two agents, three correction
cycles. No factory. Track exposed telemetry only. Working ledgers stay in session
files; this deployment plan and directly related documentation belong to the kit.

## Deployment and acceptance result - 2026-09-14

Endpoint: https://iot-dv2-us92-0914-app.azurewebsites.net

| Stage | Actual evidence | Result |
|---|---|---|
| BootstrapResourceGroup | New RG create; 2026-09-14T22:21:45Z | Succeeded |
| Plan | Exact B2 capacity 1; 22:24:08Z | Succeeded |
| ProducerData | 11 creates reviewed, Storage Deny/Disabled and enforced NSP; no resource deletions | Succeeded |
| ProducerApp | 5 creates, 5 default-property modifications within new RG reviewed; public-access switch explicitly approved; final nested resources deployment 22:33:31Z | Succeeded |
| Readiness | 2 creates: new custom role plus conditioned assignment; 22:35:34Z | Succeeded |
| ProducerPublish | Deployment ID `96499e0c-ff3e-45dc-a33d-95f79d812f66`; RuntimeSuccessful, one successful instance, no failures | Succeeded |
| Hosted health | Live and ready both HTTP 200; Python 3.11, one worker, eight threads, Always On | Pass |
| Hosted portal/data routes | All nine pages and their corresponding data routes HTTP 200 | Pass |
| Synthetic baseline | Run `11779618-138d-4200-aebe-1354f16fcc35`; 600-second warmup, all nine surfaces queryable | Pass |
| Baseline thresholds | 100 samples, 10 distinct timestamps and 545.499637-second span per surface | Pass |
| Independent operator Logs query | 100 distinct observations per surface, 900 total; all marked synthetic and operational use prohibited | Pass |
| Final runtime | Stopped, running=false, pending=0, parked=0, worker_error=null | Pass |

### Live isolation and roles

The new group contains only six top-level producer resources: B2 plan, App
Service, Storage, Log Analytics, Direct DCR and NSP. Child resources include
the two tables, blob container, perimeter profile/rule/association and producer
roles. No Cognitive Services account, model, project, Functions app, add-on
workspace/storage or Foundry identities/roles were deployed.

The app identity has exactly the expected new-resource assignments:
Monitoring Metrics Publisher at the DCR; Storage Blob Data Contributor at Storage;
and the observation-readiness custom role at the workspace, retaining the
EnergyObservations_CL condition. Storage has shared keys and anonymous blobs
disabled, public network Disabled and default Deny. Its sole NSP association
reports Enforced/Succeeded.

The public anonymous portal is intentionally enabled under the user's explicit
approval. The demo is stopped, but the app and retained resources remain billable.
Existing producer and Foundry resource groups were not modified by this rollout.
The only approved subscription-level governance change was Microsoft.Quota
registration. No quota increase was requested.

### Residual diagnostic limitation

The initial observation query probe returned 403 during fresh RBAC propagation;
after propagation it allowed observation queries and all baseline checks passed.
The final audit probe reports `AuditNoVisibleRows`, `verified=false` and
`audit_denied=false`. Do not interpret this as verified audit denial or a proven
leak. Effective negative-access evidence remains inconclusive; no role was
broadened to change that result.

### Source, evidence and verdict

Local Foundry source and its operational deployment/config/export/doc integration
were removed with explicit approval. Producer-only tests and documentation were
updated; existing producer behavior was retained. The source folder remains
untracked and no Git commit was created.

Session evidence files:

- `us92-producer-acceptance.json`: nine page/data checks, RunId, measured baseline,
  final stopped/drained state and APPROVE verdict.
- `us92-producer-logs.json`: independent operator run-scoped query results.
- `domainsV2-deploy-run.json`: goal/outcome, approval boundaries and retrospective.

Stage output logs are in `build\us92-validation`; the approved ZIP remains
`build\us92-producer-20260914\domains-v2.zip`. Environment-specific configuration
and build output are ignored by Git.

Verdict: **APPROVE for producer deployment and synthetic-log acceptance**, high
confidence from independent package review plus hosted objective checks.
This is not a comprehensive security audit or verified negative audit-access
verdict. Story 92 receives an evidence summary, not automatic state closure.
