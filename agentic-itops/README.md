# Agentic ITOps — Foundry agents and skills

Reference implementation of the agent portfolio for the **Agentic ITOps**
solution: agents run IT operations, humans govern. Azure AI Foundry is the
framework; Azure SRE Agent is the Catalyst that opens the door and the
incident-response component inside it.

## Read-only log-to-agent bridge

**Deployed and live-verified: `ops-orchestrator:7`, Midstream, 2026-09-19.**
The first bridge milestone is questions about logs directly in Foundry, not
another manually requested incident investigation:

`Foundry OpenAPI tool -> authenticated review gateway -> private worker -> Log Analytics`.

The existing worker identity reads `EnergyObservations_CL` from its configured
workspace and allowed surfaces. `catalog` discovers recent synthetic runs within
seven days; `query` selects one run and a window of at most two hours, optionally
one entity. Neither operation accepts KQL, a workspace, a table, or a row limit.
Oversized, partial, conflicting, or non-neutral evidence is rejected rather than
presented as a complete answer. Measurements produce evidence-backed statistics
and citations; missing data is not evidence that equipment is healthy.

In the existing Foundry project, select **ops-orchestrator, version 7**, and ask
directly in its Playground; no review-portal investigation request is needed.
For example:

> Find the latest available synthetic Midstream run using the log catalog, then
> use its reported observation window to read the logs and summarize the pump
> vibration: first, maximum, and last values with units. Discover the run and
> asset rather than asking me for their IDs. Cite the query evidence and state
> the historical-evidence limits. Do not diagnose a physical cause or assess
> current health.

This discovery-led flow was verified against 200 independently captured source
observations. The targeted pump query returned 80 observations, 20 per metric,
and vibration first/maximum/last values of 1.399875 / 2.466374 / 1.399896 mm/s.
Additional live cases verified `no_data` for an unknown asset and
`insufficient_evidence` for unsupported current-health or definitive-cause
conclusions. All query arguments, stable evidence fields, citations and
executing worker/gateway build hashes matched the independent oracle.
The retained software-acceptance record is
`.build\log-bridge-r1\live-acceptance-v7.json`; it is not operational approval.

This path is optional (`ITOPS_LOG_BRIDGE_ENABLED=false` by default). Enable it on
worker and review only. The review gateway accepts the exact parent Foundry **account/resource**
managed identity with the application-only `Logs.Read` role;
`ITOPS_LOG_BRIDGE_CALLERS_JSON` must grant that role only. It then uses the
review identity's existing `Worker.Invoke` access to the private worker. No
Function ingress is made public and no source workspace role is added.

`python -m deployment.log_bridge_access --config <context.json> --plan <new-plan.json>`
produces a read-only access diff. After deployment validation, `--execute` with
that plan, its validated `--plan-sha256`, and a fresh `--journal <directory>`
adds only the log role/assignment,
exact Easy Auth caller, feature settings, and review hostname to the existing
Foundry egress allowlist. Existing settings and roles are preserved; unknown
write outcomes are reconciled rather than replayed. For later infrastructure
deployments, retain `logBridgeEnabled`, `logBridgeFoundryClientId` in the services
parameters and the exact review hostname in foundation `foundryAllowedFqdns`.
The bootstrap's isolated `deploy-worker` operation deploys only the worker
package, without SQL elevation, migration, or unrelated Function rollouts.
Bootstrap execution also takes an exclusive, persistent per-deployment claim
before writing its journal or contacting private services. A restart or overlapping
container cannot re-execute a claimed incomplete deployment: reconcile the retained
claim/journal and use a newly approved manifest instead of deleting the claim.
Completed deployment receipts remain read-only on replay. Journal writes use
writer-unique staging files and only update in-memory state after atomic replacement.
Before ZIP submission, bounded read-only SCM readiness checks retry transient
gateway failures (502/503/504). Authentication failures still stop immediately;
exhausted readiness never submits a ZIP or automatically replays a deployment.

Use `logBridgeFoundryClientId`, not the project identity's client ID. Native
OpenAPI authentication to App Service uses the **parent Foundry resource
identity**, as documented in the
[dedicated Microsoft guide](https://learn.microsoft.com/azure/app-service/configure-authentication-ai-foundry-openapi-tool#find-the-parent-foundry-resources-managed-identity-ids).
The general OpenAPI guidance's project-identity wording must not be used for this
path. This is an account-level trust boundary; use separate Foundry resources
when unrelated projects need isolation. The controller's explicit
`retire_project_caller: true` migration removes the superseded bridge-only
project grant and caller entry, never unrelated roles. The existing registered
`api://<services-client-id>` audience and assignment-required policy stay intact.
If selecting the documented HTTPS alternative, explicitly set
`native_tool_audience` to the exact review HTTPS origin in the access-controller
configuration. This adds an alias on the same services API without removing
existing URIs or changing permissions. Register a new immutable Q&A version
with that exact tool audience; the gateway's v2 JWT audience remains the services
client GUID. URI collections are compared independent of Graph's ordering.
An alias is not itself proof that native token acquisition or Q&A works.
The verified version-7 deployment uses this HTTPS alternative. A correctly
registered `api://` URI is documented as supported; these results do not prove
that all such URIs are invalid.
Bridge-only managed-identity reads have a 30-second timeout and zero retries;
the incident-runtime default remains five seconds. An identity timeout returns
an explicit dependency error, never an empty/healthy result. Before diagnosing
gateway failures, enable bounded App Service error capture and wait for its
configuration restart; retain exception types without tokens or source payloads.

The question-answering agent is a **new immutable version** of the existing ops
orchestrator. The incident runtime remains pinned to its earlier versions.
Native Foundry Q&A usage is recorded separately from incident-job accounting:
it does not reuse an expired investigation approval or imply that the
nine-agent incident workflow is fixed. Proactive schedules, notifications,
automatic remediation and automatic paid retries are not enabled by this bridge.

## Continuous Midstream Watch: observation-only milestone

This increment adds scheduled observation capture, not anomaly detection or
agent analysis. New deployments are disabled by default: verify the deployed
builds before controlled activation, then complete fresh-source acceptance.
The completed version-7 log Q&A acceptance above does not validate the watch.

**Live acceptance completed on 2026-09-19.** The watch is enabled at
https://app-review-gcjgvzpp44b4i.azurewebsites.net/watch. A fresh Midstream-only
simulation produced 90 observations across nine frames; independent Azure log
queries matched the watch's exact event/value digest, with no duplicate counts.
Pause retained 20 observations and unchanged checkpoints while the producer
continued; resume caught up after a verified timer-host replacement. Periodic
reconciliation completed without changing the 90-event evidence set. The test
simulation is stopped and drained; automatic observation remains enabled.
The full regression passed 2,403 tests. Local release and acceptance receipts
are retained under `.build\watch-m1\`, including `r1-live-acceptance.json`.
This does not enable anomaly detection, Foundry analysis, alerts or remediation.

The worker discovers eligible Midstream observations, captures bounded source
intervals into immutable evidence, and maintains durable collection progress.
It never invokes the legacy `ingest`/`coverage`/`detector` chain or constructs a
paid incident runtime. SQL schema deployment is explicit, not a startup action.
Existing incident runtime artifacts and log-tool registrations remain unchanged.

The authenticated review application exposes `/watch` and `/api/watch` when
`ITOPS_WATCH_UI_ENABLED=true`. Access additionally requires an exact Entra user
object ID in `ITOPS_WATCH_VIEWERS_JSON`; investigation entitlements do not grant
watch access. The page obtains status through the private worker's existing
authenticated service boundary. No new public Function ingress is required.

Worker activation uses `ITOPS_WATCH_ENABLED` and the host setting
`AzureWebJobs.watch_observe.Disabled`; both must permit execution. The versioned
non-secret configuration is held in `ITOPS_WATCH_CONFIG_JSON`. The worker uses
the existing runtime artifact solely for its approved producer/workspace
authority, not for an expired paid-run approval. Deploy with the timer disabled,
apply the additive watch migration and exact worker grants, verify the new
packages, then activate. Disabling the timer retains evidence and progress.
Settings changes restart the host asynchronously; an in-flight capture may
finish. Confirm `/api/watch` reports `enabled=false` and `status=paused`, then
verify the checkpoint and evidence counts remain unchanged before declaring
the pause effective. Resume with the same configuration to catch up.

A successful ZIP/Oryx deployment is not proof that the new application is
serving requests. Wait for the new application startup before another settings
change, and verify fresh `/api/watch` responses contain the expected
`gateway_build.content_sha256` and `worker_build.content_sha256`. If startup
failed, diagnose its logs; restart only after the build has finished, never
during an Oryx build. Do not bypass authentication to perform acceptance.

Generate a fresh activation boundary once, then retain that exact configuration
across pauses and restarts. Do not regenerate it on each deployment:

```powershell
$watchConfiguration = [ordered]@{
    watch_id = 'midstream-observations-v1'
    version = '1'
    activated_at = [DateTime]::UtcNow.ToString('o')
    visibility_delay_seconds = 0
    stale_seconds = 180
    reconciliation_seconds = 600
}
$watchConfiguration | ConvertTo-Json -Compress
```

Activation is an ingestion-time boundary. Late measurements ingested afterward
are eligible; activation does not request a replay of all historical runs.
Source workspace, producer and Midstream scope cannot be supplied through this
configuration. They come from the worker's approved source authority. Policy
identity excludes enablement so pause/resume preserves progress, but changing
the configuration of an existing watch is rejected rather than silently
reinterpreting its retained evidence.

The Bicep parity settings are `watchEnabled`, `watchUiEnabled`,
`watchConfiguration`, and `watchViewerObjectIds`. Keep those parameters aligned
with the live watch settings on subsequent infrastructure deployments.

Interpret status conservatively: a successful source query may contain no
observations; complete means complete **as queried**, not proof that every
expected asset reported. Source quality, observation timestamps, ingestion
timestamps and capture timestamps are distinct. No recent observations is not
equipment recovery. Watch data remains synthetic and operational use prohibited.

### Milestone 2: trusted numerical tools

Milestone 2 adds an independently controlled numerical analysis pass over
committed watch evidence, not a Foundry monitoring loop. It was deployed and
accepted on 2026-09-20 after correcting growing-run cursor starvation and source
checks that incorrectly rejected harmless overlapping-capture metadata updates.
Bounded pager wrapping now makes progress under continuous arrivals; evidence
identity, complete-set checks, accepted receipts and SQL fencing remain enforced.

Live acceptance matched all 280 observations in an owned synthetic run against
the independent Azure source. The same finding progressed from active to
`recovery_observed` while simulation continued, with 22 immutable run revisions.
Reference medians/MAD/thresholds and persistent deviation/recovery were checked
against source values. Analysis-only pause left collection advancing; resume
continued retained state across actual timer-host replacements. The four
read-only tools, immutable replay, invalid revision rejection, protected access
and rendered portal were exercised. All 2,544 regression tests passed.

Collection and numerical analysis remain enabled; the owned test simulator was
stopped and drained. No Foundry monitoring loop, alerts or remediation were
enabled. Bootstrap failures include bounded module/line and allowlisted I/O
diagnostics without exception payloads or arbitrary paths. SQL failure metadata
also checks bounded exception causes and suppressed contexts for allowlisted
SQLSTATE/native codes and authentication/connection/timeout categories; raw
provider messages and credentials are never retained. A failed bootstrap
attempt must be reconciled before a new manifest is authorized, not replayed.
Retained live
acceptance receipts are local, ignored artifacts under `.build/watch-m2/r3/`.

The initial Midstream Watch Pack covers approved pump vibration, bearing
temperature, speed and active-power measurements. A reference deviation is not
an engineering-limit breach or a verified physical cause. Reference readiness,
quality, persistence, observed recovery, trend and signal comparison remain
separate numerical results; missing data never establishes recovery.

`ITOPS_WATCH_ANALYSIS_ENABLED` and `AzureWebJobs.watch_analyze.Disabled` control
only the analytical timer. `ITOPS_WATCH_ANALYSIS_CONFIG_JSON` holds its bounded
configuration and required `approved_pack_sha256`; mismatched code/pack approval
fails closed. Source authority comes from the existing watch configuration.
`ITOPS_WATCH_ANALYSIS_UI_ENABLED` adds read-only numerical status to `/watch`,
using the same explicit `ITOPS_WATCH_VIEWERS_JSON` allowlist. Disabling analysis
must not disable collection or erase retained findings.
Collection is scheduled at second 0 and analysis at second 30 of each minute to
reduce routine contention. This offset is not an ordering guarantee: independent
SQL fencing and evidence-set verification remain mandatory.

The optional `ITOPS_WATCH_ANALYSIS_TOOLS_ENABLED` gateway exposes four typed
POST operations below `/agent-tools/watch`: `read_watch_evidence`,
`profile_signals`, `run_analytical_check`, and `read_finding_history`.
`agentic_itops.service_watch_analysis.tool_spec(gateway_origin)` generates the
matching OpenAPI contract. Requests select immutable snapshot and revision IDs, supported
methods and bounded evidence pages, never arbitrary queries, URLs, executable
code or live policy overrides. Read finding history for an approved run to
discover its snapshot/revision IDs; the existing log catalog supplies run IDs.
Profile/check operations require both IDs: one evidence snapshot may have multiple
evaluation cutoffs. They recompute using the retained baseline, cutoff and pack,
then verify equality with the committed numerical result. Evidence reads are paged
neutral measurements, never raw source Context or simulator fault labels.

The fixed ten-minute reference needs ten valid observations. Deviation/recovery
requires three valid consecutive samples; robust trend uses six-point windows
and three non-trend windows to observe recovery. Thus a returning signal may
clear deviation before its trend has settled. Neither result proves a repair.
Independent `watch-analysis/001` tables store accepted-evidence projections,
immutable snapshots and superseding revisions. Only the worker gets analytical
SQL access; immutable artifacts have no UPDATE/DELETE permission.

Native callers reuse the exact parent Foundry account's existing `Logs.Read`
identity boundary; the gateway uses the review identity's private
`Worker.Invoke` access. There is no new source grant or public Function ingress.
The version-7 Q&A agent definition is unchanged: tool registration into a pinned
autonomous watch profile belongs to milestone 3, not this rollout.

For infrastructure parity retain `watchAnalysisEnabled`,
`watchAnalysisUiEnabled`, `watchAnalysisToolsEnabled`, and
`watchAnalysisConfiguration` alongside the existing milestone-1 parameters.

### Milestone 3: agent-directed watch (bounded synthetic acceptance complete)

This increment adds automatic periodic and change-triggered assessments without
a manual investigation request. The separate pinned `midstream-watch` profile
uses the existing Foundry project and model; `ops-orchestrator:7`, collection and
the approved numerical recipe remain independent. The model selects read-only
analytical checks; the worker enforces evidence scope, validates conclusions and
persists assessment provenance. It cannot change rules, send alerts or operate
equipment.

Pump admission is independently controlled by `ITOPS_WATCH_AGENT_ENABLED`.
`AzureWebJobs.watch_assess.Disabled` controls the shared timer, so it remains
false when either approved watch is enabled; that does not enable a paused
watch. Protected assessment views are gated by
`ITOPS_WATCH_AGENT_UI_ENABLED`; `/api/watch/agent` is read-only, not a model-run
endpoint. Infrastructure exposes matching `watchAgentEnabled`,
`watchAgentUiEnabled`, `watchAgentConfiguration` and `watchAgentBuildSha256`
parameters, defaulting to disabled. Paid admission requires the exact approved
running worker content identity.

Each review is limited to three provider calls, six tool calls and 90 seconds.
The last admitted provider response disables tools and must finalize against
already-returned evidence, or explicitly report insufficient evidence. Budget
reservation precedes the durable invocation intent, which still precedes every
provider submission; budget denial must not create a phantom outstanding call.
Its enforced budget shares the existing project's monthly ledger and ceiling,
retaining approved pricing rather than inheriting the incident runtime's
observe-only mode. Unknown provider outcomes retain conservative accounting;
no blind paid retry is permitted. Failed, pending, uncertain and outdated
assessments must not appear as healthy-equipment verdicts.
Numerical facts require exact numeric equality, so equivalent JSON numbers such
as `25` and `25.0` agree; there is no rounding/tolerance, boolean equivalence or
string-to-number conversion. Original proposed values remain receipt-hashed.

The version-2 model contract uses short, server-bound signal and fact selections.
Interpretations and alternatives cite current catalog facts directly; the worker
resolves their exact values and assigns presentation fact IDs, rather than asking
the model to transcribe hashes, paths, numbers and a second layer of citation IDs.
Raw model selections remain receipt-hashed alongside the fully resolved assessment.
Full audit identities remain in the durable evidence manifest. History has no
current-fact options. The model still selects its checks, scope and interpretation;
unknown/out-of-scope references fail instead of being repaired. Version-1
assessments retain their original format and strict replay validation.
The watch omits the legacy portfolio's unrelated citation-format guidance;
other consumers retain it by default. Invalid references are never repaired.
Bounded diagnostics distinguish duplicate fact IDs, unknown evidence references
and references to prior assessments, signal identities or audit hashes, without
retaining rejected values or raw exception messages.

The version-3 contract removes model-authored interpretation codes: the worker
derives each code from the selected category using an explicit fixed mapping.
The model still chooses the category, scope, checks, evidence and alternatives;
derivation does not relax numerical validation or repair rejected older output.
Versions 1 and 2 remain frozen and independently replayable. Before semantic
validation, version 3 privately journals schema-valid short selections and
value-free reference bindings. Compact APIs expose only audit hashes/counts,
never the rejected proposal; a diagnostic record cannot become an assessment.

**Milestone 3 was accepted on 2026-09-20 at 12:42:55Z** for bounded synthetic
periodic/change-triggered monitoring, not operational approval. The immutable
receipt is `.build/watch-m3/r9/acceptance.json`. The following history is retained
so previous rejected and uncertain attempts are not mistaken for successful runs.
R5 was deployed and independently
replayed its first automatic insufficient-baseline assessment: six exact facts
and both selected tools. Subsequent reviews, including one on ready-baseline
evidence, failed the combined unknown-evidence/duplicate-fact check. The rejected
proposals were not retained, so their precise reference mistake is not known.
R7 deployed and produced two independently verified periodic assessments, but
four subsequent reviews during the anomaly/recovery test failed reference/scope
validation. The numerical detector identified the injected vibration/power change;
the AI layer is not yet accepted as reliable. R8 passed 2,807 tests, registered
`midstream-watch:2`, and deployed with exact serving identities verified. Protected
reads preserve the original version-1 assessments, mark profile mismatch, and
do not spend model budget. Its first automatic ready-baseline review failed
`watch_agent_interpretation_category_differs`; no unsupported assessment published.
The exact rejected category/code combination was not retained. AI admission was
paused at 10:52:01Z on 2026-09-20. The R8 normal-source run stopped at 10:54:17Z
and drained; independent source capture retained 270 unique observations.
No R8 anomaly was injected.
Investigation verified an interface defect: category and interpretation code
were independent model fields, while semantic validation required an exact
mapping absent from the schema and instructions. The implemented version-3
contract removes the redundant model-authored code and derives it explicitly
from the selected category; all evidence checks remain unchanged.
R9 passed 2,888 tests, registered `midstream-watch:3` and deployed with exact
serving identities verified. Its fresh run produced seven available automatic
reviews with no failed/uncertain review: periodic insufficient-evidence results,
change-triggered supported changes, then observed recovery. Independent source
replay verified the supported change and both selected recovery checks.
The normal-phase reviews did not claim full normality. Offline replay confirmed
that all-signal numerical tools and scoped normal assessments work; the actual
historical fallback dispatches could not be confirmed. Byte-bounded raw-evidence
pages can require a smaller page; unavailable evidence must never imply normality.
Below-threshold patterns, contradictions, injected provider failures and
interrupted finalization were exercised offline, not claimed as live scenarios.
The owned run stopped
and drained with 490 unique source observations; AI admission is paused.
An explicit worker restart preserved all review states and accounting, and
protected reads caused no model spending. The R9 run accounted USD 0.123900370
under the unchanged shared monthly ceiling (application accounting, not an invoice).
Prior valid assessments and historical failures remain unchanged, with no blind
retries. Native `ops-orchestrator:7` Q&A previously passed an independent fresh-log
regression. Collection and numerical analysis remain enabled. Milestone 2 is
unchanged. Milestone 4 provides the accepted read-only operator portal on these
contracts, preserving uncertainty and coverage boundaries rather than presenting
every available assessment as a healthy-equipment verdict.

### Milestone 4: read-only watch operator portal

**Accepted 2026-09-20 at 14:06:07Z**, following M3 acceptance:
[open the authenticated watch portal](https://app-review-gcjgvzpp44b4i.azurewebsites.net/watch).
The immutable acceptance receipt is `.build/watch-m4/r3/acceptance.json`.
Its three service cards separate collection,
numerical evaluation and agent scheduling. A successful collector check does
not make old source observations fresh, and paused scheduling does not erase
retained reviews.

Use **Run scope** to narrow the returned records, then **Signal coverage &
values** to inspect covered/uncovered signals, baseline readiness, sample
quality and reference/current measurements at an exact snapshot and revision.
Numerical deviation, trend and recovery reads reuse the approved analytical
tools without running a model. Current values describe the pinned evidence
cutoff, not a live sensor stream or an engineering limit.

Agent details show assessed signals, exact cited facts, selected checks,
interpretations, alternatives and evidence gaps. Fact/evidence links open
already-retained documents. **Review timeline** preserves failed and uncertain
attempts alongside available results; a newer pending, running or failed
attempt does not turn the previous available result into a current verdict.
Revision/profile mismatches and stale evidence remain visibly historical.
Observed recovery is not equipment repair.

The page makes five bounded initial status/list reads and loads details on
demand. It does not poll, start investigations, schedule model calls, alter
configuration or send alerts. Explicit refresh only repeats read requests.
Bounded/truncated lists are labelled; absence from a returned list is not proof
of complete asset coverage or health. Existing authentication, nonce CSP and
private-worker boundaries are unchanged.

M4 passed 2,896 regression tests and 10 isolated real-Edge scenarios, followed
by authenticated live interactions for run selection, nine-fact recovery,
seven-review history, four-covered/six-uncovered signal coverage, numerical
revision history and completed refresh. Exact serving hashes match the validated
archives. Browser checks corrected the flat latest/`previous_available` API
projection, dynamic system theme changes and narrow-screen detail readability.

Both hosts were delivered because the existing package recipe includes watch
assets in both archives. Backend, profile3, numerical policy, runtime artifacts,
SQL schema and grants are unchanged. The first post-upload read still reached
the old review process during normal warmup; a fresh read verified the new
process without an extra restart or deployment retry.
All access/identity guardrails passed, and the original recovery artifact and
23 admissions were preserved. Portal/deployment model spending was zero;
accounting remains 6,268,330,420 nanodollars under the existing shared ceiling.
Collection and numerical monitoring remain enabled; **paid AI review admission
remains paused**, and the owned simulator is stopped and drained.
Alerts, remediation and the unrelated legacy incident-workflow failure remain
outside this acceptance.

### Milestone 5: controlled recipe improvement (capability accepted)

M5 adds bounded strategy proposals and isolated historical evaluations; it does
not authorize a candidate to replace the active watch profile automatically.
Existing numerical policy, source scope, grounding rules and the shared model
budget remain authoritative. M6 starts only after M5 acceptance.

Recipe views use the existing watch viewer allow-list and authenticated private
worker proxy. The read surface is `/api/watch/recipes` with bounded
`plans`, `plan`, `job` and `comparison` reads. No public submit, approve, retry
or model-run endpoint is added. The independent `watch_recipe_evaluate` timer
and recipe UI are disabled by default. Execution requires an operator-approved
plan artifact and exact running-build identity; a portal refresh is never
execution approval.

The M5 capability was accepted on 2026-09-20 using release r4: genuine proposal,
immutable candidate registration, isolated evaluation, visible comparison and
rejection without promotion. **The candidate did not qualify.** The development
normal case showed no improvement; the held-out normal/recovery outputs failed
alternative-grounding checks, and the held-out change output cited a fact outside
its declared signal scope. These invalid outputs were not published as assessments.
No guard was weakened and no failed case was retried to obtain a passing result.

The four-case evaluation used nine settled provider calls and five numerical-tool
calls, accounting for USD 0.056558480. Shared accounting ended at USD 6.414884410
of the existing USD 9.90 limit, including the first proposal's retained unknown
reservation; these are application-accounting figures, not a billing invoice.
All 23 live watch3 admissions and their outcomes remained unchanged. Both recipe
and live AI execution are paused; M1/M2 continue, the read-only portal is enabled,
and no alerts/remediation or production canary ran. Missing/stale/contradiction
safety cases remain offline fixtures, not claimed live coverage.

Exact proofs and the candidate decision are retained under
`.build\watch-m5\r4\{acceptance,candidate-decision}.json`; Story 93 records the
rollout. Accepted M4 remains the rollback baseline. Any future execution requires
freshly validated runtime/registration/build pins and explicit bounded approval;
candidate registration is never production approval.

The recipe compiler accepts only finite investigation-strategy choices: check
priority, covered/ready signal selection, a five- or ten-row evidence page,
profile refresh policy and explicit recovery checks. It preserves frozen watch
profiles 1/2/3 and all existing numerical and grounding rules. The proposer has
no tools; candidate evaluations reuse the existing worker-mediated tools against
exact historical snapshot/revision/context pins.

Provider-facing proposer schemas use the existing supported strict-schema
subset. Local output validation remains stricter: `reason_refs` uniqueness
is enforced locally because Foundry rejects the `uniqueItems` keyword.
Changing a remote definition requires a new immutable registration and
hash-bound plan, not replay of a consumed job.

Operator preparation is offline and fail-closed:

- `scripts\prepare_watch_recipe.py cases` verifies the predeclared development
  and held-out cases against retained capture hashes, reconstructing an original
  context only if its hash matches exactly.
- `scripts\register_watch_recipe.py prepare` freezes a proposer or compiled
  candidate registration plan. `register` requires that exact approved hash and
  a persistent registration journal; registration neither invokes nor activates
  the agent.
- `scripts\prepare_watch_recipe.py proposal` packages one development-only
  proposal job; `evaluation` requires the actual validated proposal, exact
  candidate registration and separately hash-pinned four-case evaluation
  approval. Neither command supplies production approval.
- Execution uses `.runtime\watch-recipe-execution-plan.json`, exact registration
  plan/receipt files and explicitly named `.runtime\watch-recipes\<sha>.json`
  documents. The packaged plan and running build must match
  `ITOPS_WATCH_RECIPE_PLAN_SHA256` and `ITOPS_WATCH_RECIPE_BUILD_SHA256`.
  Only the enabled timer seeds work; reads never seed or execute it.

`watch-recipes/001` adds four worker-only SQL tables for plans, jobs, immutable
events and approval records. Its permissions do not grant the review host SQL
access. Historical evaluations do not write live watch admissions or results.
Unknown provider outcomes retain conservative budget accounting and are not
automatically retried. The read-only portal distinguishes available artifacts
from qualified comparisons and makes no live-health claim.

### Milestone 6: reusable compressor watch (accepted)

**M6 r6 was accepted on 2026-09-21.** The deployed shared collector and Watch
engine serve isolated pump and compressor scopes with exact pack/profile
bindings. Bounded live trials established grounded normal, anomaly and
`observed_recovery` outcomes. The recovery-only third trial opened its paid
window only after both numerical concern families and freshness qualified;
one review and three provider calls produced an evidence-cited return-to-reference
assessment, explicitly not an equipment-repair claim.

`.build\watch-m6\r6\acceptance.json` binds those outcomes across the explicitly
authorized trials, actual serving identities, final guardrails and test reports.
Earlier inconclusive or unaccepted outcomes remain unchanged. All trial sources
are stopped and drained. Collection and numerical watching remain enabled;
paid Watch/recipe admission is paused. Pump history and the shared budget cap
are unchanged. No alerts or remediation are enabled.

`domainsV2` authors a separate
fictional Midstream gas-compressor asset, rather than relabeling Upstream data.
Its four channels cover suction/discharge pressure, power and a vibration index.
The existing ten Midstream observations and pump scenarios are preserved; the
four compressor observations are appended, and each degradation scenario leaves
the other asset at its normal values. These are synthetic screening examples,
not equipment operating limits or physical-health authority.

First activation projects retained source evidence under the existing per-tick
limits before complete analytical revisions are available. A pending
`analysis_source_incomplete` marker is not a healthy-equipment verdict.
Failure counters remain retained after catch-up and recovery. SQL diagnostics
extract only allowlisted codes from a bounded, cycle-safe exception chain,
including suppressed driver context; raw provider messages and credentials are
never logged. A recovered connection attempt does not establish its root cause.

The producer rollout used its existing resources and identity, a maintenance
barrier and a conditional archived replay-state transition. Accounting and
settings were preserved; the completed trial source is idle/drained. The deployed Watch
integration reuses one complete M1 evidence stream with separate analytical
identities and exact pack/profile bindings. Existing pump histories and recipe
results remain pump-owned; compressor views must not reuse them as their own.

Compressor registration artifacts have explicit separate package names:
`.runtime\watch-compressor-agent-registration-plan.json` and
`.runtime\watch-compressor-agent-registration-receipt.json`. They do not replace
the pump registration or create a separate model budget. No alerts/remediation,
permanent AI enablement, or automatic candidate promotion is included.

The separate `midstream-compressor-watch:1` profile is registered, independently
read back, and exercised in the bounded trial. Registration alone does not enable the Watch worker.
Its compiler profile version, remote version and v3 assessment-envelope format
are separate identities. Offline registration preparation uses
`scripts\register_watch_agent.py prepare --profile-name midstream-compressor-watch
--profile-version 1` with the existing project endpoint and an ignored `.build`
output directory; actual registration additionally requires the exact plan hash
and tenant. Existing pump profile defaults remain compatible.

The infrastructure entry point and module expose matching default-off
`watchCompressorAnalysisEnabled` and `watchCompressorAgentEnabled` parameters,
separate `watchCompressorAnalysisConfiguration` and
`watchCompressorAgentConfiguration` objects, and the exact
`watchCompressorAgentBuildSha256` execution pin. Bounded rollout also requires
`watchCompressorAgentExpiresAt`, an explicit UTC admission cutoff; it defaults
empty, not unlimited. The existing analysis and
assessment timers are enabled when either corresponding watch gate is enabled;
each watch still enforces its own gate. There is no second collector, separate
model budget, or compressor recipe timer. An empty compressor configuration
leaves the second watch unconfigured.

Each explicitly authorized live acceptance window is limited to 45 minutes, three shared-counter
admissions and at most nine provider calls. Pausing/resuming must retain the
original cutoff; no automatic window extension or paid retry is authorized.
An already-admitted review retains its existing 90-second bound. Expiry is an
unattended safety backstop, not a substitute for pausing and draining at close.

Recovery qualification must cover both persistent deviation and rolling trend
on the same immutable snapshot/revision, with ready signal coverage and fresh
evidence. Returning to the baseline is not sufficient while a trend episode
remains active. In the 2026-09-21 trial, deviation recovery was observed at
05:52:29Z, but the return-transition trends settled at 05:56:32Z. The third
review used the earlier revision and correctly reported `supported_change`.
Do not suppress that concern, relabel the result as recovery, or extend the
consumed admission window. A further agent closure review requires separately
authorized paid admission and qualifying fresh evidence.

Use `scripts\qualify_watch_recovery.py` for this offline operator check
(`python scripts\qualify_watch_recovery.py --help`). Supply retained
`profile_signals` and `run_analytical_check(method="recovery")` receipts, or
profiles plus separate `persistent_deviation` and `trend` receipts. The combined
recovery tool already evaluates both episode-producing concern families.
The qualifier requires explicit approved pack/scope/immutable bindings and a
qualification time; it checks exact covered signals, quality, episode recovery,
distinct recovery evidence and freshness. Historical episodes and valid
co-observation comparisons may remain; unaffected signals need not invent a
recovery episode.

The pack's 90-second sample-age check is relative to the immutable analytical
cutoff, not the operator's wall clock. Wall-clock cutoff freshness can use the
existing agent policy's 600-second bound only with `--agent-configuration` and
`--agent-configuration-sha256` binding the exact approved scope configuration.
That hash is the canonical JSON digest, not the file-byte hash. Unbound widening
and policies above 600 seconds are rejected; the pack's sample-age guard remains
unchanged. A baseline-ready profile also does not imply that every analytical
method is ready: trend requires six consecutive valid post-baseline samples.

The output separates numerical recovery from freshness. Exit 0 means checks
passed at the explicitly supplied instant, 2 means they did not, and 1 means
invalid inputs. That instant is operator-supplied, not a trusted live clock.
Every outcome denies admission/execution authority, agent recovery establishment
and milestone acceptance. This is a preflight aid, never a replacement for the
worker's live admission guards or a new grounded agent outcome.

The retained `r6\bounded-trial-outcome.json` explicitly records
`m6_accepted: false`, completed source/safety closure, and grounded fact-pointer
verification for all three reviews. Trial accounting increased by 59,268,990
nanodollars; the shared total is 6,474,153,400 against the unchanged 9,900,000,000
cap at the first close. Previous failed/unknown accounting remains retained.
The second-trial outcome, `r6\trials\t2\bounded-trial-outcome.json`, also records
`m6_accepted: false`: two new reviews/four provider calls, numerical recovery
qualified, no recovery admission before expiry. Its accounted delta is
19,908,240 nanodollars; the shared total at that close was 6,494,061,640. The unused review
allowance does not authorize extending or reopening the expired window.

The recovery-only third trial was separately authorized. It used a new window
of at most 15 minutes, opened after qualification with at least 180 seconds
remaining for startup and observation. Its grounded `observed_recovery` result
completed before admission was paused at 13:28:56Z. The final shared accounted
total is 6,517,622,210 nanodollars; all M6 trials together account for 102,737,800
nanodollars above the accepted M5 baseline. Historical failure/unknown accounting
is retained. All 24 final guardrails and six role checks passed; the live portal
shows the scoped recovery evidence and synthetic-use warnings.

Controlled-improvement reuse is implemented offline through an explicitly named
compressor baseline: `compressor_baseline_binding()` and
`compile_recipe(proposal, baseline_binding=binding)` produce the versioned v2
candidate. `candidate_definition(compiled, offline=True)` is intentionally
offline-only. Existing evaluation/context/comparison functions validate exact
case, watch, pack, profile and retained-prior bindings. Scripted four-case
execution proves the shared software path, not improved model quality.
Qualification reports `offline_candidate_supported_not_authorized`; live
execution plans remain v1-only, registration rejects this offline candidate,
and compressor recipe views remain unavailable. M5 v1 hashes and the rejected
pump candidate are unchanged.

Local portal integration now uses actual worker-facade fixtures: both logical
watches retain the same complete 14-row source evidence while snapshot/revision
ownership and pack bindings remain distinct. The fixture has only one frame,
so its empty findings mean insufficient baseline, not a demonstrated healthy
compressor. Separate live normal/change/observed-recovery acceptance is complete;
this does not constitute unattended production activation or an accuracy claim.

Source contract: `domainsV2\docs\midstream-compressor.md`. The sealed source-only
delivery proof is `domainsV2\build\m6-release-r1\source-deployment-verified.json`;
it explicitly does not claim live compressor detection or overall M6 acceptance.

### Reactive investigation and proactive watchlists: Phases C and D

**Phase C R5 worker and review are deployed; the $20 total shared model cap is
applied. Execution remains disabled while live authentication evidence is
unresolved; neither R5 populated scope trial has started. Phase D starts only
after C passes live acceptance.** Story 93 continues on the existing
Azure target and the accepted A/B foundation below.

The earlier activation preflight identified an integration mismatch: the retained global
embedding policy is `observe_only`, while the reactive executor requires an
enforced embedding policy. The deployed r2 correction derives an enforced, versioned reactive embedding policy
from the retained pricing and token bounds, sharing the existing project cap and
ledger without changing the legacy setting or creating a separate allowance.
R2 worker/review delivery and default-off serving were verified on 2026-09-22;
the r1 evidence remains retained. Live acceptance also requires genuine original-lineage, complete
shared-ledger and scope-correlated timer evidence, not inferred audit receipts.
The worker uses Flex Consumption, which does not support Console/SSH or Kudu
advanced tools. Its private deployment endpoint is not an application-container
execution path. R2 adds an independently default-off, authenticated private
worker audit endpoint and scope-correlated timer logs to capture the missing
evidence using existing worker permissions. The private audit transport and
complete paged shared-ledger export were exercised through the existing review
identity; SQL still executes only as the worker. No review SQL access, browser
audit route, grants or infrastructure were added.

The first bounded r2 acceptance attempt enrolled both scopes, but stopped before
anomaly injection: deployed `host.json` filtered out Information-level timer
records, and adaptive sampling could also discard required traces. Successful
host requests do not establish scope-correlated acceptance evidence. Admission,
execution, the reactive timer and audit access were disabled; the owned synthetic
source was stopped and drained. Both scopes reported zero investigations and the
shared ledger remained at 6,517,622,210 nanodollars against the unchanged
9,900,000,000-nanodollar cap.

The deployed r3 correction narrowly enables reactive timer/audit user Information
logs and excludes Trace telemetry from sampling while preserving default Warning.
Actual scoped unsampled timer evidence and fresh, model-free enrollment were
verified without deleting the prior history or reusing expired authority.
The subsequent owned pump trial collected current observations, but its
analytical revision lagged by more than eight minutes while bounded run scans
cycled through 17 retained runs. No investigation was admitted. The source was
stopped and drained, all temporary reactive/audit gates were explicitly closed,
and the complete shared ledger remained unchanged at 6,517,622,210 nanodollars.

The deployed r4 scheduling correction prioritizes bounded recent evidence/revision
hints while preserving an independent historical sweep, and orders analytical,
output and reactive timer slots. Worker-only delivery completed on 2026-09-22;
authenticated reads verified the actual r4 worker with the retained r2 review,
unchanged A/B histories and shared accounting. It is not functionally accepted.
Fresh bounded enrollment and genuine scoped timers were verified before execution
was enabled. The pump trial still admitted no investigation: actual analysis
invocations took approximately 15.6-18.6 seconds, overlapping the projector's
15-second offset. A current-run case retained the active deviation, but reported
`current_method_insufficient` until the independent six-sample post-baseline
trend window was ready. Producer ten-minute baseline readiness alone is not
complete analytical readiness. The owned source was stopped and drained;
admission, execution, timer and audit gates were explicitly closed at 23:05:46Z.
Complete shared accounting remained 6,517,622,210 nanodollars, and both scopes
retained zero investigations. No compressor anomaly was injected.

The R5 correction was deployed on 2026-09-23: worker delivery completed at
12:28:10Z and review delivery at 12:31:33Z. Actual authenticated serving evidence
subsequently verified both R5 component identities; provider delivery success
alone did not establish that the review process had refreshed. It is not yet
accepted.
Its reactive timer coordinates actual analysis -> projection -> admission
completion for one scope. An expiring SQL-owned scope lease also gates the
standalone analytical/output timers, preventing concurrent same-scope stages.
The timer starts at second 20, but correctness depends on completion and
fencing, not that offset. Preparation exceeding 40 seconds or returning an
unhealthy stage cannot admit paid work.

Recent output case keys provide bounded priority alongside historical scanning.
Transient pre-admission eligibility observations do not consume the terminal
case/material-revision decision key; claimed or paid attempts remain nonretryable.
New investigations retain their admitted projection and verify its original
snapshot, numerical revision and accepted event identities as live evidence
grows. Normal append-only growth does not replace the candidate. Integrity
failure, material change/recovery, expiry and the original evidence age still
fence subsequent calls; the age limit is not refreshed by newer observations.
The collector atomically publishes a private accepted-event index in its existing
run JSON, capped at 2,000 identities. Continuation verifies complete count/hash,
the admitted subset and bounded primary-key receipt/interval provenance for
additions. Missing, inconsistent or overflowed indexes fail closed; they are
omitted from public run views. Historical snapshot identity fields are unchanged.

The authorized $20 total shared model cap was applied at 12:48:37Z on
2026-09-23 using the default-off worker timer maintenance action and the existing
transactional monthly amendment. Both policy-bound artifacts and the stored
monthly cap were verified, rather than relying on a configuration setting.
The observer timed out after the action completed; the original timer receipt
was recovered read-only instead of repeating the financial action. Native and
public verification at 13:00:36Z showed $6.51762221 accounted and $13.48237779
remaining. Historical unknown attempts retain their conservative charges.
The action issued no model calls, added no HTTP write endpoint or SQL permissions,
and its temporary approval authority was removed with maintenance disabled.
A fresh authenticated public budget read at 14:46Z confirmed the same accounted
amount and all three configured/stored/effective limits at $20; this does not
replace the earlier complete native-ledger evidence.

An explicit empty `ITOPS_WATCH_VIEWERS_JSON` list is deny-all, not anonymous
access: the review app starts, unauthenticated Watch reads remain 401 and all
authenticated Watch reads return 403 without contacting the worker. Missing,
malformed, duplicate or zero viewer identities still fail configuration. This
supports the separately approved temporary deny-and-restore live auth check;
restore the original allow-list and verify authorized reads before paid work.
The live gate is still unresolved: the earlier denial probes returned 200, not
an authenticated 403. Browser-script capture was unreliable, and subsequent
server-log correlation has encountered asynchronous App Service recycling and
startup failures. The request-log adapter's query separator and ARM-token renewal
were corrected, but the final attempt still failed its actual logging-process
readiness gate before changing the viewer list. Host metrics during these attempts
showed repeated 91-99% CPU readings and memory reaching 87%; this is evidence of
resource pressure, not a proven sole cause of the startup failures.
Temporary request-log configurations have been restored exactly after each
bounded attempt; no successful auth seal exists. At 14:40Z, closure checks
verified the original review settings, all paid/audit/maintenance/timer gates
closed, the source stopped and drained, and the bootstrap and SQL-administrator
guardrails intact. A new authenticated read at 14:43Z verified both R5 serving
identities and disabled admission/execution after restoration. Response
text, desired app settings, platform warmup requests and successful deployment
receipts are not substitutes for a real browser-correlated 200/403/200 sequence.

Acceptance must account for actual stage completion, bounded case-scan
latency and complete analytical readiness, not just nominal timer ordering.
Populated acceptance must still prove the original 120-second freshness bound
rather than widening it or deleting history. Original-lineage,
deduplication, stale/recovery, populated portal and final accounting acceptance
remain outstanding.

Phase C automatically investigates meaningful active cases using the existing
Foundry incident portfolio and pinned Watch evidence. The design binds each
investigation to its stable case, material revision, original observation
snapshot and analytical revision. Durable deduplication, cooldown, expiring
build-bound admission and the existing shared AI budget limit paid work.
Historical/stale cases, normal data and recovery-only transitions do not become
new investigation authority. Invalid citations remain failures, never silently
replaced or discarded. Partial, failed, uncertain and completed investigations
remain visibly distinct; completion is not human acceptance or permission to
execute a recommendation.

The local citation prerequisite now supplies a refreshed developer-role
trusted-ID scope and exact-ID planner instructions without weakening validation
or retrying rejected output. The reviewed registration changes only the planner
instructions and is now registered and independently read back: ops-orchestrator
version 8, the other eight agents version 5. Registration made no model calls
and did not itself replace the deployed B worker. C worker and review delivery
are complete; populated live investigation acceptance remains pending. The old rejected citation value
was not retained, so its exact historical cause is not claimed.

The rollout keeps admission and execution off until fresh packages,
additive SQL migration/grants and actual serving identities are verified.
The deployment catalog now includes `watch-reactive/001`, with all five table
sentinels checked before applying an untracked schema. Only the worker receives
reactive SQL permissions: decisions and stages are append-only, and no reactive
table grants DELETE. Review reads through the authenticated worker gateway,
not direct SQL. See the [backend contract](agentic_itops/watch_reactive/README.md)
for enrollment, original-evidence freshness and paged stage reconstruction.
The C r1 additive migration and exact grants were applied, with historical
migrations unchanged and the original SQL administrator restored. Multipart
evidence now uses offset-relative chunk boundaries; complete reassembly and
hash checks cover Unicode/escaped content and the actual incident result.
Original-evidence freshness is projected independently from persisted pins and
SQL read time, without fetching a new source snapshot.
Default-off serving verification on 2026-09-22 confirmed both frozen C build
identities, all 24 Functions, preserved accepted histories and unchanged shared
AI accounting. This serving seal is not reactive functional acceptance.
Paid AI use is authorized for bounded synthetic acceptance, not an increased
budget or reopening of expired approvals. The read-only Watch portal will show
case-linked findings and paged stage evidence. No browser trigger/retry commands,
automatic remediation, tickets, paging, repair claims or automatic closure.
Teams sending remains disabled because no destination is configured.

Phase D will add periodic evidence-backed early-warning watchlists and
meaningful-change digests, keeping unchanged normal data quiet and distinguishing
missing/stale evidence from recovery. Its implementation and live acceptance
follow C; it is not included in the A/B acceptance receipts.

### Watch outputs and notifications: Phases A and B

**Phase A R3 accepted for retained synthetic evidence; Phase B R1 deployed and accepted
with notification admission/sending disabled and no destination.** These
phases extend the accepted Watch instead of replacing its detection engine.
Phase A introduces stable, evidence-bound cases, an evolving read-only timeline
and deterministic notification previews. Phase B adds a durable delivery outbox
and a Teams adapter after Phase A is verified.

R2 live acceptance found a prior-profile projection error and a default-list
response exceeding the gateway limit. R3 delivers both corrections; exact
worker/review builds and preserved M6 histories/accounting were verified before
re-enabling the projector. Live pump projection has passed the previously blocked
historical-profile run, and compressor default-list pagination now returns
bounded complete response envelopes. Both scoped portal deep links render
retained case timelines. Live acceptance at 2026-09-21T22:37:56Z verified all
seven case details, 13 original-bound historical assessments (including genuine
four-plus-three paging), stable material revisions/previews across repeated
complete sweeps, and no new projection failures. Four prior pump failures remain
in cumulative history; they were not reset. The immutable acceptance receipt is
`.build/watch-outputs-a/r3/acceptance.json`, SHA256
`84f1e34ff26dbc99668f88551d240027d92c491b8ac30cdfc31e4a9ee4225b5c`.
This is retained-evidence acceptance, not current equipment health or live
notification delivery. AI admission and external sending remain paused.

Phase B's durable backend and scoped portal are deployed. Its read-only API is
`GET /api/watch/notifications` with `outbox` and `read_delivery` operations;
there are no browser send, retry or reconcile routes. Admission
(`ITOPS_WATCH_NOTIFICATIONS_ENABLED`), dispatch
(`ITOPS_WATCH_NOTIFICATION_SEND_ENABLED`) and receipt visibility
(`ITOPS_WATCH_NOTIFICATIONS_UI_ENABLED`) are independent, default-off gates.
The accepted rollout keeps admission and dispatch false, sets
`AzureWebJobs.watch_deliver_notifications.Disabled=true`, and enables only
the scoped read-only notification UI.
Enabling read access must not enable notification work or change Phase A
preview-only records.

The delivery-receipts section is explicitly capability-gated for each analytical
scope and uses manual bounded outbox/receipt paging. It never treats an empty
disabled view as evidence of no backlog, HTTP acceptance as a posted message,
or a delivery state as a human case outcome. SQL registration adds six
notification tables with worker-only SELECT/INSERT; only policy and outbox
tables receive UPDATE. Review continues to read through the authenticated worker.

Phase B R1 acceptance at `2026-09-22T01:23:25Z` verified the actual worker/review
builds, all 22 Functions, disabled notification timer, both scoped notification
panels, and unchanged seven cases/previews and 13 original-bound historical
assessments. All complete response envelopes remain within 128 KiB. The
proof-bound private migration journal records the additive six-table migration
and exact grants applied, with the original SQL administrator restored and
bootstrap stopped/disarmed. Disabled notification reads do not query those
tables; this is not a populated-outbox or live transport acceptance.

The immutable receipt is `.build/watch-outputs-b/r1/acceptance.json`, SHA256
`961edc76ac89d537b142aea5f2763cec171186eb1c858ab1a98219670e1134d8`.
The release passed 700 targeted product checks; acceptance tooling separately
passed 27 verifier checks and 37 browser-helper checks. These are not a
full-suite claim. Pump/compressor admission history remains 23/6, with shared
accounting unchanged at 6,517,622,210 nanodollars. No new model calls, resources,
destination enrollment or external notification sends were initiated.
Open the [Watch portal](https://app-review-gcjgvzpp44b4i.azurewebsites.net/watch)
and select either analytical scope to inspect its disabled delivery receipts.

Future activation requires a separately approved, expiring build/scope/destination
authority and explicit enrollment watermark; historical preview documents never
become send authority. OAuth managed identity and an explicitly approved signed
callback are distinct authentication modes, with no automatic downgrade.
Attempts are retained before network submission; ambiguous outcomes remain
uncertain, without automatic retry. Live destination authentication, workflow
owner/co-owner continuity and correlated visible-message receipts remain
separate onboarding and acceptance gates.

Prior-profile assessments retain their original immutable history, but cannot
be grafted into the active profile's case assessment. A `profile_mismatch`
state must not block independent numerical projection. Store documents have
a 400,000-byte ceiling; API pagination additionally reserves 4 KiB within the
128 KiB full-response ceiling for worker/gateway identities and scope metadata.
Pages may therefore contain fewer records than requested and expose their
continuation cursor. An individually oversized result still fails explicitly.
After UI setting changes, wait for the new application startup and probe the
authenticated route; control-plane settings alone do not prove route readiness.

Keep the numerical condition, AI assessment, notification delivery and human
case status separate. Repeated scans of the same evidence must not create new
cases or messages. Missing/stale observations cannot imply recovery; observed
return to reference does not establish equipment repair or close a human case.
Historical backfill/replay remains historical and cannot emit current alerts.
Invalid model output stays unavailable rather than becoming a plausible
notification. The first release adds no acknowledgement/closure commands,
automatic investigation, ticket creation or remediation.

**Live Teams delivery is blocked:** this environment does not yet have Teams.
The adapter and its fault-handling tests can be delivered, but external sending
stays disabled until a supported integration and specific test destination are
approved/configured. An HTTP acknowledgement from a workflow is not proof of a
posted Teams message. No exactly-once external-delivery guarantee is claimed.
The intended new integration is Teams Workflows, not retired connector URLs or
Graph migration permissions. Verify authentication, workflow ownership and
actual destination receipts when onboarding the channel.

The user authorized paid AI consumption for this delivery within the existing
shared budget and admission controls. This does not reopen expired M6 trial
windows, increase the budget, or authorize automatic recipe promotion.
The accepted M6 history above remains unchanged. Delivery scope and the
missing Teams prerequisite are recorded on Story 93, comment **7748745**.

## Domains V2 deployment planning

**Current checkpoint: architectural fixes deployed; Midstream final analysis still blocked.**
The new `us93-portfolio-v2` contract separates model analytical payloads from
application-owned incident identity. Result schema 2 binds each validated stage
to the immutable candidate through a trusted identity envelope; projection
checks that envelope against SQL-owned candidate bytes. Legacy v1 schemas and
results remain readable, and unexpected model identity fields are rejected,
never repaired. Running-build admission and durable stage journals are deployed,
with all nine updated Foundry definitions bound at exact version 4.

The single approved r3 verification used the same retained Midstream evidence
and the verified v3 application build. Four stages validated and retained their
outputs: industry signal, triage, runbook memory and RCA. The remediation planner
then failed strict trusted-citation validation at `citations[2].source_id`
(`enum`); the coordinator propagated that failure. No final result exists.
All 16 chat calls and 3 embedding calls settled, with USD 0.335789806 accounted
(conservative application accounting, not a billing invoice).
The exact rejected source ID is not retained, so the evidence does not establish
whether it was mistyped, invented or otherwise out of scope. No citation was
rewritten or dropped to manufacture success. No paid retry, acceptance,
publication, closure or physical action followed.

The September18 Midstream browser test has generated and delivered 200 neutral
observations over 20 frames, including measurable pump changes and one final
baseline-like frame after automatic recovery. The run is stopped and drained.
The new source and approved non-enforcing test usage settings are deployed.
The archive-loader issue is corrected and actual worker ingestion completed.
The review portal then executed one pump investigation, but its model workflow
failed output validation with no saved result. Live diagnostics confirm
non-enforcing usage mode and preserved accounting; the specific failing schema
field from that original attempt remains unclassified. End-to-end acceptance
remains incomplete.
The deployed validation-boundary correction now records bounded agent, boundary, keyword
and safe field paths before legacy error truncation, without rejected values.
It preserves strict validation and terminal failure semantics; this diagnostic
change alone does not establish or fix the original Midstream model defect.
The authenticated portal confirms the original error record was truncated.
One separately approved diagnostic batch then proved identical evidence and ran
once, but failed with `AgentFailure` rather than `ValidationError`; no result was
saved. Its usage is settled. The deployed safe classifier identified
`agent substituted another incident fingerprint` from the retained record,
without another AI call. The rejected value and agent identity were not retained.
An initial copy-instruction mitigation was later superseded by the versioned
application-owned identity contract above. Earlier r3 admission was blocked by
malformed Azure deployment-status responses and private-verification timeouts;
authenticated running-build admission now removes that per-batch dependency.
The earlier uncertain bootstrap upload remains untouched. The corrected SQL
migration and all application deliveries completed, with bootstrap disabled/
disarmed and the original SQL administrator restored. The remaining r3 failure
is a classified citation-validation failure, not an incident-identity, spending
cap or deployment-admission failure.

The [Story 93 deployment package](docs/deployments/us93-domains-v2-foundry/README.md)
contains the complete architecture, delivery plan, diagrams, cost/data/AI
assessments and supporting reviews for Domains V2 feeding all nine Foundry
agents. It proposes a separate operator review interface while keeping
Domains V2 producer-only and synthetic results non-operational. This is a
partially deployed implementation, not a completed all-nine workflow.
Foundation, private application services, authenticated review and version 4 of
the nine Foundry agents are deployed. An earlier version-3 seven-agent workflow
persisted its genuine result. The frontend authentication issue is corrected,
and model-free recovery has transferred that result into the live review UI.
The actual analysis is **incomplete / insufficient evidence**, not an accepted
incident: one reasoning stage completed and six report evidence gaps. Acceptance
and closure remain blocked by the existing complete-analysis gate. The two
lifecycle agents and knowledge publication, retrieval and revocation remain
incomplete. The
[application integration checkpoint](docs/deployments/us93-domains-v2-foundry/execution/application-integration.md)
records current live evidence and unfinished gates. The reference demo below
remains distinct.

### Explicit non-enforcing test usage accounting

Default usage policies remain enforced. An explicitly approved test may use
`usage_mode: "observe_only"` in the runtime `budget`, each host's
`ITOPS_EMBEDDING_BUDGET_JSON`, and the operator approval's `limits`.
The approval must also contain:

```json
{
  "usage_policy": {
    "mode": "observe_only",
    "chat_policy_sha256": "<hash of the exact new chat BudgetLimits>",
    "embedding_policy_sha256": "<hash of this host's exact new embedding BudgetLimits>"
  }
}
```

Use new policy versions and `BudgetLimits.parse(...).sha256`; do not fabricate
hashes, inflate numeric limits or reset ledgers. Worker and publisher each need
`ITOPS_OPERATOR_INVESTIGATION_APPROVAL_JSON`; their embedding policy hashes may
differ because their technical deadlines differ. Remove
`ITOPS_CHAT_LIMIT_AMENDMENT_JSON` when explicitly switching to observe-only.
Existing numeric usage ceilings remain reference values but are not enforced
for newly authorized observe-only workflows. This allows billable usage without
an application spending ceiling; Azure quotas still apply.

Historical hashes, reservations (including unknown outcomes) and accumulated
costs remain unchanged. Diagnostics identify the current mode using
`caps_enforced: false` and a null effective spending limit, without relabeling
historical workflows. Missing or mismatched approvals fail closed.
Source/actor authorization and approval expiry still apply to each future test;
persistent mode configuration is not perpetual authorization. Context/history
bounds, output-token ceilings, execution deadlines, citation validation,
synthetic-only restrictions and human-review gates remain in force. This does
not enable retries, reopen failed attempts or approve knowledge publication.

### Separate synthetic acceptance preparation

The recovered weather-station result remains unchanged. The approved follow-up
prepares a new, explicitly synthetic analyzer-data scenario from the existing
Domains V2 replay; it is not evidence of a real application outage.
Scenario controls and expected outcomes stay in an evaluator-only artifact,
outside neutral observations and model input.

The activation update is now deployed to worker, tools, publisher and review.
Twenty neutral observations for the separate run are ingested in the existing
Azure Log Analytics workspace and verified against their submitted content.
The explicitly approved operator ingestion role remains assigned at the single
DCR scope. This is **code and data delivery**, not a completed new agent run:
the new source/run is active, consumer-managed-identity ingestion and SQL-derived
detection are complete, and the approved candidate-bound model renewal is active.
The new reasoning attempt failed because a provider response did not complete;
SQL has no new analysis result. All seven reasoning agents were invoked, but
invocation counts are not successful-stage evidence. The user approved bounded
provider diagnostics, an 8,192-token response ceiling, and exactly one replacement
under the unchanged cumulative limits. **That release is deployed to all four
services, and its single replacement has now failed with `ValidationError`.**
The original failure is truthfully visible as a failed diagnostic, not a completed
analysis. The replacement has no persisted model result. Its seven chat calls and
two embeddings are settled; cumulative accounting is USD4.877064082, including
the five unchanged historical unknown chat reservations. No further paid attempt
on that Downstream workflow is authorized. The read-only diagnostic update is now live and identifies
an **enum validation failure in `citations[].source_id`**: a returned citation
did not match the trusted-source allowlist. It exposes no rejected value or model
output and does not weaken validation. No additional model calls were made.
No human decision has been fabricated. See the
[live checkpoint](docs/deployments/us93-domains-v2-foundry/execution/application-integration.md)
for receipts and remaining gates.

All nine new immutable v3 prompt versions are registered and read back in
Foundry, with v1/v2 preserved. The deployed worker packages those v3 bindings;
no new model result is claimed by registration or application deployment.

Activation uses an explicitly renewed, unchanged cumulative model allowance.
Detector-driven reasoning uses an optional
`detector_authorization` inside `ITOPS_OPERATOR_INVESTIGATION_APPROVAL_JSON`:
exact `producer_key`, `run_id`, `policy_sha256` and `candidate_sha256`. Admission
requires one enabled exact-signal policy, rederives the candidate from complete
SQL-committed observations, and reserves at most one model workflow per
reasoning/postmortem/hygiene kind for that incident. Changed hashes, missing
source receipts and expired approval fail closed. This is not an automatic
review approval or permission for detector fan-out. Already persisted results
remain recoverable without another model request.

Internally generated consumer jobs do not all contain a nested review source.
Their direct review lookup/diagnostics require an optional `root_job_id` context:
the original source-authorized submission and immutable SQL descendant links
must prove the selected child belongs to that source. The related UI forms expose
the context explicitly; an unrelated same-run job is not authorized by it.
The corrective review release is deployed, and actual child lookup, readiness
and budget inspection pass. Existing root advancement remains bounded
to one selected job; no model step is advanced before candidate/budget admission.

Review scope activation preserves the existing Key Vault catalog reference:
bootstrap operation `review-scopes` checks `previous_review_scopes_sha256`,
appends only one run/source and one already-authorized actor entitlement, and
reads the new secret version back. It cannot broaden producer/domain/surface
permissions, remove old entries, or rotate the session/OIDC credentials.
Runtime archive artifacts use the explicit packaging names
`runtime-archive-1.json` through `runtime-archive-8.json`.

The consumer detector supports optional exact `entity_id` / `location_id` /
`tag_id` / `phase` selection. A selector requires entity and location; omitted
tag/phase mean an exact null match, not a wildcard. Policies without a selector
retain their previous matching behavior and approval hashes. Selected policies
need their own exact approval hash; the offline package's rollout policy remains
disabled. Neither these source changes nor offline proof enables a live detector,
invokes models, approves knowledge or changes human review gates.

Run the offline preparation from this subproject; use a new run UUID and an
explicit UTC start:

```powershell
$run = [guid]::NewGuid().ToString()
.\.venv\Scripts\python.exe scripts\prepare_acceptance_scenario.py `
  --run-id $run --start "2026-09-17T22:00:00Z" `
  --output .build\acceptance-analyzer-new
```

The command uses the sibling Domains V2 replay and observation constructor,
validates all 200 emitted rows per case, and selects 20 exact-signal observations.
It requires one detected reference-change episode with observed recovery and
zero episodes in a separately identified normal control. The output contains
neutral observations, a disabled policy, evaluator-only proof and file hashes.
Existing output directories are rejected. No Azure credentials or network
connections are used; these files are **not** live ingestion or model acceptance
receipts. Never feed `evaluator-only.json` to the detector or models.

The [execution checkpoint](docs/deployments/us93-domains-v2-foundry/execution/README.md)
records current prerequisite changes and outstanding deployment gates. The
foundation and application resources are deployed, but a successful full
all-nine lifecycle has not been demonstrated. The existing three-agent demo
is not the planned all-nine workflow.

The approved [foundation stage](docs/deployments/us93-domains-v2-foundry/execution/foundation.md)
uses GPT-5.6-luna with azd/Bicep. It provisions infrastructure only: no application
services or schedules. The subsequent service stage established private
connectivity to SQL and evidence Storage; neither was opened publicly.
Foundation status alone does not imply all-nine application acceptance.

The [service-stage quote and gates](docs/deployments/us93-domains-v2-foundry/execution/services.md)
keep the approved USD 250/month services allowance separate from the USD 500
foundation allowance. The [all-nine registration path](docs/deployments/us93-domains-v2-foundry/execution/registration.md)
uses reviewed plan digests, durable version journals and exact read-back; all
nine existing names now have verified version 2, with version 1 preserved.
The [publisher delivery ledger](docs/deployments/us93-domains-v2-foundry/execution/publisher.md)
now implements fenced publication/revocation work and eligibility-aware
reconciliation. Private service hosting is deployed; actual approved knowledge
publication/retrieval/revocation acceptance remains pending.

The [review runtime entry point](docs/deployments/us93-domains-v2-foundry/execution/runtime-entrypoint.md)
documents required production configuration and the fail-closed app factory.
The [observation contract probe](docs/deployments/us93-domains-v2-foundry/execution/observation-contract-probe.json)
records successful read-only decoding of 10,530 retained producer observations
across all nine surfaces, using the operator identity rather than a consumer MI.

The reference demo **runs without Azure** — no subscription, no Foundry
project, no credentials. That is enforced by a test, not just claimed
([`tests/test_offline_guarantee.py`](tests/test_offline_guarantee.py)).

What that does and does not prove is worth being precise about, because
the honest answer is "half the system":

| | Offline | Needs Azure |
|---|---|---|
| Signal Normalizer, adapters, correlation | **really tested** | — |
| Change-Safety Gate, policy evaluation | **really tested** | — |
| Alert Hygiene scoring | **really tested** | — |
| Knowledge retrieval (BM25) | **really tested** | hybrid semantic ranking |
| Agent loop wiring, contracts, gate enforcement | **really tested** | — |
| **Quality of model reasoning** | **not tested** | yes |
| Tool-call behaviour, auth, live data shapes | **not tested** | yes |

The deterministic half is genuinely exercised: normalization has exactly
one correct answer, the gate is a pure function, and both have real test
suites. The probabilistic half is only *wired* offline — `StubReasoner`
is deterministic templating, not a model, and says nothing about whether
GPT-4o produces good hypotheses.

That boundary is not theoretical. Deploying to a real project
([docs/deploying-to-azure.md](docs/deploying-to-azure.md)) immediately
surfaced three defects the offline suite could not have caught — see
[architecture.md](docs/architecture.md#what-offline-testing-proves).

```bash
cd agentic-itops
pip install -r requirements.txt

python -m agentic_itops demo          # the full incident loop
python -m pytest tests -q             # unit and prerequisite regression tests
python evaluations/run_evals.py       # 41 evaluation cases
```

---

## What this is not

It is not an observability platform, and adding one is out of scope. The
customer already has signals. This layer **normalizes them, reasons over
them, grounds that reasoning in the customer's own operational knowledge,
and hands execution to something accountable.**

| Layer | Who | Build here? |
|---|---|---|
| Collect telemetry — Azure Monitor, Datadog, Splunk, Prometheus | existing tooling | **No** |
| Normalize → reason → recommend | **these agents** | **Yes** |
| Execute the change | Azure SRE Agent, runbooks, automation | **No — wrap it** |
| Visualize | Workbooks, Grafana | **No** |

---

## The portfolio

**CODE** = deterministic, unit-tested, bound to Foundry as an OpenAPI tool.
**PROMPT** = a Foundry agent: instructions plus declarative tool bindings.

| # | Agent / skill | Host | Status |
|---|---|---|---|
| 0 | [Ops Orchestrator](agents/00-ops-orchestrator) | PROMPT | instructions + manifest |
| 1 | **Signal Normalizer** | **CODE** | implemented, tested |
| 2 | [Triage & Dedup](agents/02-triage-dedup) | PROMPT | instructions + manifest |
| 3 | [RCA Investigator](agents/03-rca-investigator) | PROMPT | instructions + manifest |
| 4 | [Runbook & Memory](agents/04-runbook-memory) | PROMPT | instructions + BM25 backend |
| 5 | [Remediation Planner](agents/05-remediation-planner) | PROMPT | instructions + manifest |
| 6 | **Change-Safety Gate** | **CODE** | implemented, tested |
| 7 | [Incident Comms](agents/07-incident-comms) | PROMPT | instructions + manifest |
| 8 | [Postmortem Drafter](agents/08-postmortem-drafter) | PROMPT | instructions + manifest |
| 9 | **Alert Hygiene Analyst** | **CODE** + PROMPT | implemented, tested |
| 10 | [Industry Signal Pack](agents/10-industry-signal-pack) | PROMPT | 6 verticals |

### The rule that decides code vs prompt

Code when it must be **deterministic, auditable, an authorization boundary,
or high-volume**. Prompt when it needs **judgement, synthesis, or handling
patterns nobody anticipated**.

Two consequences of that rule are not negotiable:

**The Change-Safety Gate is code.** It is an authorization boundary, and the
text it reasons over — alert descriptions, log lines, ticket bodies — is
attacker-influenceable. A prompt can be argued out of its instructions. If
the component deciding *"may this agent restart that production cluster"* is
a model, there is no defensible answer for an AI Workload Security Assessment.

**The Signal Normalizer is code.** Schema translation has exactly one correct
answer. If the same payload normalized differently on two runs the fingerprint
would change, deduplication would break, and every downstream agent would be
reasoning about a different incident.

### How each prompt agent's instructions are organised

Every `agents/*/instructions.md` follows one order, so reviewers can compare
agents and a change can be checked mechanically
(`tests/test_instruction_depth.py`):

1. **The problem you solve** - the operational problem, who reads the output,
   and what it costs to claim too much or to say nothing useful.
2. **Where you sit in the workflow** - what trusted code and earlier stages
   already did, who reads the output next, and what is not this agent's job.
3. **What you receive** - a field guide to the real input, written as "use
   what is present" because more than one caller runs these agents.
4. The agent's method - its reasoning procedure as ordered steps.
5. **Sector lens** - what the role needs to know about the four energy
   segments (upstream, midstream, downstream, utilities) and how its answer
   uses it. The industry signal pack keeps this reading inside its
   `energy_utilities` section instead.
6. **How to explain it** - what each text field must contain and in which
   order, with a length budget and a weak and a strong example.
7. **Before you return** - a short self-check that mirrors what the worker
   rejects.
8. **Task completion** and the strict contract sections - the wording pinned
   by `tests/test_stage_completion_guidance.py`.

The sector lens is keyed on the data: an agent takes the segment from the
incident's `Domain` (`upstream`, `midstream`, `downstream`, or `power-grid`
for utilities) and skips the lens for any other source. The lens is never
evidence. A mechanism, a consequence or an obligation from it enters an
output only when a cited fact of the incident supports it; a framework is
named only as "may apply, unverified"; and no engineering limit, reporting
deadline or scenario name of the reference data appears in a prompt. The
same test file checks these rules; it does not check that the sector
knowledge is true, which is a review by someone who knows the segment.

An edit to an instruction file is a source change only. Foundry keeps running
the registered agent versions until the portfolio is registered again
(`scripts/register_portfolio.py`) and a worker build that carries the new
registration plan and receipt is deployed and proven by a real run.

---

## What the demo shows

```bash
python -m agentic_itops demo
```

Two scenarios ship in `data/alerts`:

**1. Four tools, one problem.** Azure Monitor, Datadog and Prometheus each
alert on the same CPU saturation on `vm-pump-ctrl-07`, and a control-room
operator opens a ServiceNow ticket about it. Four signals, four consoles,
**one incident** — including the human ticket, which is the half of the
picture most correlation layers drop.

```
INCIDENT  89ffe49f7da1  [CRITICAL]
  4 signal(s) from azure_monitor, datadog, prometheus, servicenow   <-- CORRELATED
  [ 6.20] runbook:    RB-014: CPU saturation on midstream pump controllers
  [ 3.14] postmortem: PM-2026-06-03: ...polling extension upgrade
  1. [  high] Recent change 'extensions/write' at 13:16 altered behaviour
             evidence: landed 6 minutes before CPU stepped from ~44% to ~78%
  action: restart   (prescribed by RB-014)
  EFFECT: ESCALATE -> on_call_engineer
```

**2. The gate says no.** A Sev0 on the SCADA historian. RB-021 documents the
fix as a restart, the planner proposes exactly that — and the gate refuses,
because OT assets are outside agent authority regardless of severity:

```
  action: restart   (prescribed by RB-021)
  EFFECT: DENY
    - OT boundary: operational technology assets are out of scope for agent action
```

A demo that only shows success proves nothing about governance. This one
shows the runbook, the agent and the policy disagreeing, and the policy
winning.

**Nothing executes.** Even an ALLOW only marks the action ready to hand to
Azure SRE Agent. Foundry is the brain; SRE Agent is the hands.

---

## CLI

```bash
python -m agentic_itops normalize --input data/alerts      # correlate signals
python -m agentic_itops search    --query "pump cavitation"
python -m agentic_itops gate      --action restart --resource <arm-id> --env prod
python -m agentic_itops hygiene   --input data/alert-history   # the ADR artifact
python -m agentic_itops demo      --limit 2
```

An explicitly supplied blank policy denies rather than loading the sample
policy. Policy types and freeze windows are checked before evaluation; an
allowed action also needs an explicit resource allowlist. The gate rejects
invalid affected counts and prohibits operational use of requests marked
synthetic, including dry runs. Hosting code must bind provenance from trusted
evidence; an optional request field alone is not an end-to-end isolation boundary.
The reference orchestrator now aggregates restrictive source markers across all
contributing envelopes before reasoning; model output cannot clear them.

The demo evaluates the planner's explicit target and radius. A changed target
or malformed/failed plan stops the pipeline instead of becoming an annotation.
`--at` remains available for deterministic offline scenarios but is rejected
with `--foundry`; that CLI mode uses current UTC time. Foundry responses must
complete and contain a JSON object, and oversized evidence is rejected rather
than truncated. RCA and communications also require their stage-specific typed
content; empty objects fail instead of producing a successful result. These checks
do not yet provide the planned full nine-agent schema,
citation, version-pinning or durable gate-receipt validation.

`hygiene` is the one to reach for first in a real engagement. It runs against
exported alert history with **no live incident and no production access**, so
it can be delivered inside an Architecture Design Review before any security
gate has been cleared:

```
ALERT HYGIENE ANALYSIS
  total firings:     397        rules flagged:     5
  potential volume reduction: 87.7%
```

---

## Layout

```
agentic-itops/
├── agentic_itops/          # the Python package
│   ├── envelope.py         # canonical incident envelope + fingerprinting
│   ├── classify.py         # symptom / severity / environment mapping
│   ├── normalizer.py       # skill #1 — normalize + correlate
│   ├── safety_gate.py      # skill #6 — the authorization boundary
│   ├── hygiene.py          # skill #9 — noise scoring
│   ├── orchestrator.py     # agent #0 + the offline demo harness
│   ├── adapters/           # one file per source system
│   ├── policies/           # change-safety policy as data
│   └── tools/              # stubbed tool implementations
├── agents/                 # prompt-hosted agent definitions
├── tools/openapi/          # generated OpenAPI specs for Foundry binding
├── tools/mcp/              # MCP stub server
├── data/                   # alerts, runbooks, postmortems, fixtures
├── evaluations/            # datasets + runner
├── tests/                  # pytest
└── docs/
```

## Documentation

| Document | What it covers |
|---|---|
| [architecture.md](docs/architecture.md) | design decisions, prompt-vs-code, MCP vs OpenAPI |
| [walkthrough.md](docs/walkthrough.md) | run it end to end, with expected output |
| [deploying-to-azure.md](docs/deploying-to-azure.md) | live Foundry deployment, and the API gotchas |
| [hackathon-guide.md](docs/hackathon-guide.md) | the two-day build plan and pre-work |
| [governance.md](docs/governance.md) | AIWSA mapping, the gate, the untrusted-input posture |
| [evaluations/README.md](evaluations/README.md) | what is measured and why |

---

## Going live

Everything runs stubbed by default. Two environment variables switch it:

```bash
AGENTIC_ITOPS_LIVE_AZURE=1     # Log Analytics, Resource Graph, Activity Log
AGENTIC_ITOPS_LIVE_SEARCH=1    # Azure AI Search instead of local BM25
```

See [`.env.example`](.env.example). The tool contracts are identical either
way, so going live is configuration and not a rewrite.

---

## Status

Sample implementation for the Agentic ITOps solution accelerator. The code
skills are real and tested; the prompt-hosted agents ship as instruction sets
and manifests, ready to provision into a Foundry project.

Sample data is synthetic. `vm-pump-ctrl-07`, `contoso.com` and the runbook
corpus are fictional.
