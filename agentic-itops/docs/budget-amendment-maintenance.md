# Model-free monthly budget maintenance (Story 93, Phase C R5)

`agentic_itops.service_budget_amendment.apply_pending_budget_amendment` is a
default-off worker maintenance action, not an HTTP endpoint. The existing worker
timer invokes it before considering regular reactive execution. Disabled calls
return `None` without reading artifacts, connecting to SQL, or creating clients.
The action does not migrate schema, alter permissions, invoke a model, reserve
tokens, dispatch tools, reset workflows, or release unknown charges.

## Explicit approval

Enable only for a separately approved maintenance window:

- `ITOPS_BUDGET_AMENDMENT_ENABLED=true`
- `ITOPS_RUNTIME_MONTHLY_AMENDMENT_JSON`: the exact JSON envelope below.
- All five existing gates must explicitly be the string `false`:
  `ITOPS_WATCH_REACTIVE_ENABLED`, `ITOPS_WATCH_REACTIVE_EXECUTION_ENABLED`,
  `ITOPS_WATCH_AGENT_ENABLED`, `ITOPS_WATCH_COMPRESSOR_AGENT_ENABLED`,
  `ITOPS_WATCH_RECIPE_ENABLED`.
- Remove any legacy `ITOPS_CHAT_LIMIT_AMENDMENT_JSON` authority. That existing
  service-runtime setting is not this maintenance envelope.

The envelope has **exactly** these fields:

| Field | Contract |
|---|---|
| `schema_version` | Integer `1`, not a Boolean |
| `issued_at_utc` | Explicit UTC timestamp; issue-to-expiry is positive and at most 600 seconds |
| `worker_client_id`, `worker_site_name` | Explicit worker UAMI client UUID and `func-worker-<13-character suffix>` site, matching the running environment |
| `sql_server`, `sql_database` | Exact existing SQL target, matching worker settings |
| `running_build_sha256` | Actual approved worker content identity; checked with `require_running_build` before any SQL and before amendment |
| `runtime_config_sha256` | Canonical JSON digest of the packaged runtime configuration selected by `ITOPS_RUNTIME_CONFIG_PATH` |
| `watch_budget_sha256` | Canonical JSON digest of `.runtime/watch-agent-budget.json` |
| `amendment` | All and only `MonthlyLimitAmendment` fields |
| `baseline` | Exactly `scope` and `workflows`, described below |

`amendment` includes `approval_id`, unique new `workflow_id`, exact `scope_key`,
`month_key`, `policy_hash`, `expected_limit_nanodollars`,
`new_limit_nanodollars`, `expected_accounted_nanodollars`, and `expires_at_utc`.
This narrow action permits only **9,900,000,000 → 20,000,000,000 nanodollars**,
with original accounting exactly **6,517,622,210 nanodollars**. It is a $20 total
shared project model limit, not an additional $20 or an Azure subscription limit.
The general `BudgetLedger` contract remains unchanged.

The runtime chat policy must be enforced, have the same approval ID/policy hash,
and configure the $20 cap. The watch policy must be the existing deterministic
`watch_budget(runtime_budget)` derivation. Scope is
`digest(project_endpoint(ITOPS_PROJECT_ENDPOINT))`, using the canonical consumer
digest, **not** SHA256 of raw URL bytes. Do not replace historical policy hashes.

`baseline.scope` is the complete pre-amendment `BudgetLedger.inspect_scope()`
result. `baseline.workflows` maps **every prior workflow ID** in that scope to its
`inspect_workflow(id, include_dispatches=True)` result. Its size must equal the
original scope workflow count. Maximum 256 workflows and 131,072 UTF-8 approval
bytes. Obtain the complete list using bounded, fully paginated read-only ledger
inspection; do not infer it from recent workflows. Numeric booleans do not match
the canonical native baseline.

## Prepare, apply and reconcile

1. Prepare the frozen runtime/watch policies, complete ledger baseline, worker
   build pin, and exact new workflow. Keep ordinary paid admission disabled.
2. Persist a separate approval/settings intent and full prior settings snapshot.
   Issue the approval only when deployment and restoration tooling are ready.
3. Enable the maintenance action and existing timer invocation under the worker's
   existing identity. No bootstrap SQL elevation or review SQL grant is needed.
4. The action validates both host UTC and SQL UTC, complete historical accounting,
   exact stored cap, build identity and settings. Its **only write** is
   `BudgetLedger.open_workflow`, which atomically locks and checks the month
   baseline, rejects reserved/overrun attempts, raises the cap, and inserts one
   empty workflow. Unknown reservations retain their entire accounted charges.
   The typed `MonthlyAmendmentBaseline` also binds the complete approved scope
   inventory and historical inspection snapshot inside that same transaction.
   SQL Server takes `UPDLOCK,HOLDLOCK` over the scope's workflow predicate before
   month/call/tool history reads, retaining all locks through the cap update and
   insert. This follows the existing workflow-before-month-before-call order and
   fences new zero-cost workflows as well as same-total historical changes.
   Immutable tool inventory uses shared/range `HOLDLOCK` only, not `UPDLOCK`:
   the existing worker has `SELECT,INSERT` on tools, without `UPDATE`. The
   preceding workflow fence also blocks legitimate concurrent tool recording.
   The existing schema has no scope index on workflows, so SQL Server can take
   broader scan/range locks; the bounded maintenance window accepts that cost.
   Deadlocks/timeouts propagate and roll back; there is no automatic retry or
   schema/index change.
5. Persist the returned native receipt. It reports `status=verified`,
   `action=monthly_budget_amendment`, `already_applied`, the approval digest,
   worker build, scope, original accounting, all preserved old workflows, the
   empty amendment workflow, and both `chat_month` and `watch_month` with exact
   configured/stored/effective limits.
6. Disable the maintenance action, remove its expiring JSON authority, and verify
   the restored safe state before separately authorizing regular paid execution.

Retries within the original approval window verify the same existing empty
workflow, exact new cap and unchanged original accounting/history **without
opening it again or resetting its deadline**. An expired approval fails even
after successful completion. Any exception propagates, with a fixed failure log
marker; it is not a successful or silently ignored timer result. A failure after
commit requires inspection/reconciliation of that same workflow, never a new
approval/workflow chosen to bypass an ambiguous result. Native readback is not a
billing invoice and does not establish the outcome of later paid work.
