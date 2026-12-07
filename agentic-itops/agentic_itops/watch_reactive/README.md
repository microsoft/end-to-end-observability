# Watch reactive investigation — Story 93, Phase C

`create_backend(environment, root=None, watch_id=None)` returns a backend with
`tick()` and `invoke(operation, body)`. This package does not register agents,
deploy infrastructure, send notifications, publish knowledge, approve remediation,
close cases, or execute plans.

## Upstream freshness scheduling

Collection, numerical analysis, material projection and reactive admission remain
independent, bounded stages. Numerical analysis runs at second 30, projection at
45 and reactive admission at 55. These three stages coordinate their logical
scope by minute slot: a startup catchup and scheduled firing in the same minute
do not invert downstream scope selection. A runner that misses whole slots still
rotates scopes on its next firing. Other scheduled capabilities retain their
independent rotation.

The analytical policy keeps at most 32 recent accepted-evidence run keys and 32
recent committed-revision run keys. These are advisory scheduling hints, not
replacement work queues or authority. Primary-key lookups compare retained
evidence/revision identities; no full-table JSON scan, migration or additional
grant is required. Each analysis/projector tick reserves at least one existing
keyset-sweep slot for retained history and uses remaining slots for changed runs,
within its unchanged `max_runs_per_tick`. Priority work never advances the
historical cursor. A one-run work budget keeps the ordinary sweep only.

Restarts and hint eviction do not discard work: the historical sweep remains
authoritative. Scheduling does not override evidence completeness, original
observation timestamps, scope, leases or the reactive freshness check. Slow or
incomplete upstream work must still fail closed, not gain a wider freshness
window.

## Authority and enrollment

Both independent gates default off:

- `ITOPS_WATCH_REACTIVE_ENABLED`: timer/admission.
- `ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED`: paid investigation.

The pump policy is `ITOPS_WATCH_REACTIVE_CONFIG_JSON`; the compressor counterpart
is `ITOPS_WATCH_COMPRESSOR_REACTIVE_CONFIG_JSON`. Each JSON document accepts:

An absent/empty scope policy stays disabled and unqueried even if the shared
admission gate is enabled for the other watch. A malformed nonempty policy fails
validation; the gate never supplies missing authority.

| Field | Default / requirement |
| --- | --- |
| `authority` | Explicit object below; required for enabled admission |
| `max_per_activation` | 2, integer 1–24 |
| `max_per_hour` | 2, integer 1–4; shared across both watches |
| `cooldown_seconds` | 300, integer 60–86400 |
| `freshness_seconds` | 120, integer 1–1800 |
| `lease_seconds` | 180, integer 30–1800; the lease is not renewed, so it must cover the whole portfolio run |
| `max_per_tick` | 2, integer 1–4; maximum inspected cases, at most one claim |

`authority` requires exactly:

- `activation_id`: fresh SHA-256 identifier, shared across scopes if their
  activation-count limit is intended to be shared.
- `build_sha256`: approved running worker build.
- `scope_sha256`: digest of `output_config.scope.document()`.
- `output_identity`: `output_config.identity`.
- `pack_sha256`: exact approved numerical pack.
- `not_before`, `expires_at`, `enrollment_watermark`: timezone-explicit timestamps.
  The watermark must be within the authority interval. The interval is at most
  24 hours and cannot cross an accounting month.
- `monthly_limit_nanodollars`: existing project monthly cap, not a new allowance.
- `monthly_policy_sha256`: exact existing `.runtime/watch-agent-budget.json`
  `BudgetLimits.sha256`, verified against the original runtime budget.

**The first enabled tick only enrolls.** SQL persists an effective watermark of
`max(SQL server time, declared enrollment_watermark)`. An existing accepted case
cannot launch merely because the switch was enabled. A subsequent active material
revision must have its original material reference, numerical commit/reference,
and latest observed target event after that watermark. Numerical reference and
latest target event must also be fresh and not future-dated. Unknown, recovery,
normal, unsupported, incomplete, or changed source authority cannot trigger.

Admission is globally serialized using a short SQL lock, with deterministic
case/material-revision decisions. Limits and cooldown count all claimed work,
including failed, blocked, and uncertain work. Reusing an activation ID with
changed policy is rejected. New activation enrollment fences the prior activation.
Turning execution off after enrollment never creates a later paid retry backlog.

## Actual investigation and accounting

The executor compiles and binds the existing incident registration plan/receipt
and invokes **`PortfolioRuntime.analyze`**, not the Watch assessment agent.
All nine incident agents retain their registered versions. The existing coordinator
drives memory → RCA → planner → code gate → communications, with industry and
triage preceding it. Postmortem and hygiene remain explicitly `not-triggered`:
Phase C is not authority to close cases or initiate lifecycle work.

The scoped evidence adapter supplies every original observation for the exact
pack entity/location/surface from the pinned immutable Watch snapshot. Original
event keys and source hashes are preserved; no alternate operator approval,
candidate, source run, or fabricated telemetry is borrowed. Snapshot-wide and
target-selection evidence hashes are distinct. Existing observation validation
rejects producer control/evaluation fields. Real hybrid Search remains bound to
the registered snapshot and the exact claimed producer/run; it does not use a
wildcard source scope.

The candidate also carries triage context computed deterministically from the
same snapshot rows (r23). `detector.signals` holds per active signal the
baseline-window median, latest median (last 3 good samples) and relative change.
The largest one sets `detector.baseline`/`unit`. `severity` follows a fixed rule
(>=100% high, >=30% medium, else low). `asset_context` is a fictional per-pack
asset register (criticality, `synthetic_prototype` environment, OT zone) that
the reactive `getResourceContext` returns as `found`. It is not an ARM record.

Chat and query embeddings both use the **existing project/monthly BudgetLedger
row** (`digest(project_endpoint)`). Before claiming, the executor calls
`BudgetLedger.ensure_month_limit()`. It creates the current month at the
packaged cap ($200 since r18) or raises a lower stored cap, and never lowers the
cap or resets spend. The stored cap must then equal the approved cap. There is
no separate embedding allowance. Chat uses 40 calls, 40 tool dispatches (a seven-agent
portfolio makes 2–3 model calls per agent; 16 was exhausted at the fourth
stage), up to
`min(1740, lease_seconds - 5)` seconds, and the existing bounded Watch
output/pricing. The model context is 262,144 tokens (capped by the approved chat
budget), not the 131,072-token single-watch-agent context. Multi-tool RCA
histories exceeded the smaller bound. A final output citing a source ID outside the trusted
scope gets one bounded self-correction (`citation_retries=1`, reactive path
only): the model resubmits its own complete output, the worker never edits it,
and a second invalid output is terminal. The same setting gives ops-orchestrator
one bounded resubmission if it rewrites the validated proposal, gate, or RCA. Model calls took 1–3.5 minutes each in early runs
(seconds each later), so the live runs
`lease_seconds` 1700 and `freshness_seconds` 1800, and the worker `host.json`
`functionTimeout` is 30 minutes (the worker runs on Flex Consumption). The transport checks a
conservative complete-request byte/token bound before dispatch. Embeddings retain
their configured pricing and at most three calls, with the same shared monthly
cap and a parent deadline.

Invocation intent is committed before SDK/credential/provider work; each model
and embedding attempt also has durable intent before dispatch. Authority, source,
expiry, enrollment, and running build are checked throughout execution.
Transactions never span network calls. Unknown attempts retain their existing
budget reservations and become `uncertain`; there is no automatic paid retry.
Validated stages and sanitized diagnostics survive later failures. Invalid
citations still fail through the original runtime validators.

Every candidate, stage, result and public view remains `IsSynthetic: true`,
`OperationalUse: "prohibited"`, `execution_allowed: false`.

## Knowledge learning loop

A completed investigation is projected to the review app as revision 1
(best-effort; a projection failure is only logged). The postmortem drafter
requires a real human closure, so it does not run inline. Nothing is
published automatically:
1. the human accepts, then closes revision 1 (administrative closure);
2. an idle reactive tick of the same watch finds the closed incident, validates
   its exact Close receipt, and drafts the postmortem under its own
   deterministic budget workflow (`digest(["watch-reactive-postmortem-v2",
   investigation_id])`), attempted once and never reopened;
3. the worker projects the completed draft as revision 2 through the review
   app's reactive projection endpoint (the worker is read-only on review SQL).
   The review app accepts revision 2 only when revision 1 is current and
   `closed` and the candidate evidence and source match. The incident becomes
   `needs_evidence` because the closed revision was superseded;
4. the human accepts revision 2, and a KnowledgeReviewer approves the draft;
5. the publisher indexes it.

Post-closure drafting is enabled with the review projection
(`ITOPS_WATCH_REACTIVE_REVIEW_PROJECTION_ENABLED`). It holds no case claim, so
stage events go to worker telemetry (`watch_reactive_postmortem*`). The budget
ledger still records every paid call.

Retrieval uses explicit producer+domain scopes (`ITOPS_SEARCH_DOMAIN_SCOPES_JSON`),
so lessons from earlier source runs of the same domain are cited by later
incidents. The review side uses `ITOPS_REACTIVE_REVIEW_SCOPES_JSON`. Adding a
domain means adding one explicit entry to each; wildcards are rejected.

The reactive query-embedding budget uses the parent workflow's deadline. The
3-call cap still bounds its cost. A postmortem that fails (including on budget)
is logged and leaves revision 1 unchanged.

Model self-correction (at most once per stage): if a final output has
out-of-scope citation IDs, a coordinator rewrite, or nested evidence IDs
missing from `citations[]`, the model resubmits its complete output. The
worker never edits it.

## Model-free read contract

- `status`, body `{}`.
- `investigations`, optional `case_id`, `after` (SHA-256 IDs), `limit` (1–20).
- `read_investigation`, required `investigation_id`, optional `after` (stage ID),
  `limit` (1–20).

List responses contain `investigations`, `next`, `truncated`. Detail responses
contain `investigation`, `stages`, `next`, `truncated`. Each stage record contains
`stage_id`, `sequence`, `kind`, optional `agent`, `event_sha256`, `part`, `parts`,
`content_json_chunk`, and `created_at`. Reassemble consecutive parts of one event,
parse the resulting JSON, and verify `event_sha256`; chunks are not independently
complete stage outputs. Paging remains under `MAX_RESPONSE_BYTES - 4096`.

Investigation rows retain the original `reference_time`, `latest_observed_at`,
and admission-time `freshness_seconds`. Both list and detail reads add
`freshness: {state, viewed_at, reference_time, latest_observed_at, freshness_seconds}`.
This is computed using SQL server read time and those pinned values, never a new
source query. Missing, invalid, or future-dated pins yield `unknown`; either age
exceeding the stored limit yields `stale`; otherwise the evidence is `fresh`.
Evidence freshness does not alter investigation state or confer execution,
admission, publication, or human-action authority.

No configured authority means disabled/unqueried views without SQL or model
construction. A retained expired authority permits historical SQL-only reads;
it never permits paid calls. The integration service owns the
`watch-reactive-views-v1` envelope and authorization.

## Timer and audit evidence

The worker emits scoped `watch_reactive_timer` start/end/error records with the
actual host invocation ID, watch, activation and running build. Successful and
no-op records use Information severity. The worker `host.json` must therefore
enable `Function.watch_investigate_reactive.User` and
`Function.watch_reactive_audit.User` at Information, while retaining Warning for
other application categories. Trace telemetry is excluded from adaptive sampling
so these acceptance records are not randomly discarded.

Verify the effective deployed settings and actual scoped records before paid
acceptance. Local `caplog` tests alone do not exercise the Functions host filter;
a successful generic timer request is not a substitute for a scoped record.
Do not enable SQL text instrumentation or log native evidence/token bodies.

## Persistence and validation

Deployment, not startup, applies `migrations\001_watch_reactive.sql`. The five
tables are `WatchReactivePolicies`, `WatchReactiveDecisions`,
`WatchReactiveInvestigations`, `WatchReactiveStages`, and `WatchReactiveCalls`.
Decisions and stage records are append-only; candidate/claim identity and
invocation intent cannot be deleted. Mutable investigation and call state retain
content digests. SQLite uses matching local-test migrations and explicit clock
injection; production time always comes from SQL Server.

From the `agentic-itops` directory:

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_watch_reactive_backend.py tests\test_watch_reactive_runtime.py tests\test_watch_reactive_freshness.py -q --basetemp=.reactive-test-data
```

Tests use local scripted providers only. They cover original evidence binding,
the actual coordinator runtime, shared accounting, SQL dialect/server-time
fencing, durable enrollment and dedup, concurrency, independent gates, stale and
recovery rejection, unknown outcomes, partial stage retention, and bounded reads.
