# App watch (Story 94) — test runbook

The same 9 registered Foundry agents (ops-orchestrator v8, others v5) investigate the **real,
non-production** Zava Learning app (`rg-zava-learning-vigil-scus`, workspace
`log-zava-mr764lwk5rm5y`). Scope is **investigate, ticket and show only**:
`execution_allowed=false`, and there is no paging.

## What runs

| Piece | Where | Schedule |
|---|---|---|
| `appwatch_tick`: collect → redact → detect → snapshot + candidate | `func-appwatch-gcjgvzpp44b4i` | every 5 min (`:00`, `:05`, …) |
| `appwatch_investigate`: queued candidate → 9 agents → `results/{id}.json` | same app | every minute at `:30` |
| `appwatch_replay`: one tick at a past instant (operator test aid) | same app | manual only (admin API) |
| Control Center: conversation and ticket | `app-control-gcjgvzpp44b4i` | reads `results/` every 60 s |

A candidate comes from one of two sources:
- A **fired Zava alert** (`Zava-portal-5xx-elevated`, `Zava-quiz-launch-failing`,
  `Zava-quiz-api-latency-elevated`, `Zava-grade-exports-failing`).
- A **detector breach**: two consecutive 5-minute bins over the pack thresholds, measured against a
  24-hour baseline. Examples:
  - request failure rate > 5 % (at least 20 requests per bin), or p95 latency > 2 × the median
    (floor 1 s)
  - dependency failures ≥ 10 at a rate above 10 %
  - container warnings or console errors 3 × the baseline

## Guardrails (already set)

- **$100/month hard cap.** A SQLite budget ledger is stored as blob `ledger/budget.sqlite`. It is
  separate from the worker's $200.
- **At most 100 investigations per UTC day** (`ITOPS_APPWATCH_DAILY_MAX`).
- **One investigation per fault.** A candidate that overlaps an app investigated in the last 60 min
  is marked `suppressed_duplicate` (`ITOPS_APPWATCH_DEDUPE_MINUTES`). Detector candidates also have a
  30-min per-app cooldown.
- **Evidence** is the pinned, redacted snapshot (fixed signal pack). Agents cannot run free KQL, and
  `AppGenAIContent` is never read.
- **Kill switch:**
  `az functionapp config appsettings set -g agentic-itops-us93-rg -n func-appwatch-gcjgvzpp44b4i --settings ITOPS_APPWATCH_REACTIVE_ENABLED=false`.
  Detection keeps running and candidates are recorded but not investigated. To make it permanent,
  redeploy `infra/appwatch.bicep` with `reactiveEnabled=false`.

## Test steps

0. **Pre-flight:** check that the simulator plan is still B1. An external bot downgraded it to F1 on
   09-25, which put it to sleep and made Monitor show "simulator not reachable".
   `az appservice plan show -g iot-dv2-us92-0914-rg -n iot-dv2-us92-0914-plan --query sku.name -o tsv`
   should print `B1`. If it prints `F1`, run `az appservice plan update ... --sku B1`, then
   `az webapp config set -g iot-dv2-us92-0914-rg -n iot-dv2-us92-0914-app --always-on true`.
1. **Restore Zava traffic** at a steady rate of at least 4 requests/min per app, so each bin has ≥ 20
   requests. The detectors compare against the last 24 h, so the first hours after a long silence
   have a thin baseline. Alerts still work immediately.
2. **Trigger one fault lane at a time**: quiz-nsg, quiz-appgw, quiz-pool, quiz-secret, quiz-perf or
   quiz-query. Note the UTC start time.
3. **Wait.** Expected time from fault start to a result:
   - Alert path: alert evaluation (≤ 5 min) + next tick (≤ 5 min) + investigation (about 1.5 min).
     That is **about 8–12 min**.
   - Detector path: 2 closed bins (≤ 10 min) + 5-min ingestion lag + tick + investigation. That is
     **about 15–22 min**.
4. **Look:**
   - **Control Center → Conversations.** The card is labeled *Zava · real non-prod* and shows the
     agent-by-agent conversation.
   - **Tickets.** One reactive ticket per investigation, with read-only commands:
     `az containerapp logs show`, `az containerapp revision list` and `az monitor activity-log list`.
   - **App Insights** (workspace `18dac55a-dc3e-4b9b-b7d3-95019c359e8d`):
     ```kql
     AppTraces
     | where TimeGenerated > ago(1h) and AppRoleName has 'appwatch'
     | where Message has_any ('appwatch tick', 'appwatch investigate', 'stage_validated', 'appwatch replay')
     | project TimeGenerated, Message | order by TimeGenerated desc
     ```
5. **Record for each lane** (these are the Story 94 acceptance criteria): exactly one investigation,
   latency from fault start, whether the RCA top-1 or top-2 hypothesis names the real cause, and
   `status` (completed or incomplete).
6. **Clear the fault and wait about 60 min** (the dedupe window) before re-testing the same app.
   Different apps can be tested back to back.

## Replay a past fault (no traffic needed)

```powershell
az functionapp config appsettings set -g agentic-itops-us93-rg -n func-appwatch-gcjgvzpp44b4i `
  --settings ITOPS_APPWATCH_REPLAY_AT=2026-09-24T05:30:00Z ITOPS_APPWATCH_REPLAY_APPS=quiz-nsg
# wait ~60 s for the restart, then:
$id = "/subscriptions/643febd3-3170-4110-80f9-fc8980b70a7a/resourceGroups/agentic-itops-us93-rg/providers/Microsoft.Web/sites/func-appwatch-gcjgvzpp44b4i"
az rest --method post --url "https://management.azure.com$id/hostruntime/admin/functions/appwatch_replay?api-version=2022-03-01" --body '{\"input\":\"\"}'
```

Replay keeps its own detector state (`replay/state.json`), so it never suppresses live ticks.
Candidates for apps outside `ITOPS_APPWATCH_REPLAY_APPS` are recorded but not investigated. The 60-min
dedupe still applies, so choose an app that has not been investigated in the last hour.

## Known limits (v1)

- **No approved runbooks** exist for the `zava-learning` domain yet. runbook-memory reports a gap
  (this produces a knowledge-gap ticket). The shared contract only lets the planner propose
  `annotate_incident` or `none` without a cited runbook, so the fix guidance is in the RCA hypotheses
  and ticket commands.
- The registered agent instructions are still energy-flavored. The per-case `prototype_scope_rule`
  and `industry_note` tell them this is an Azure web app with no OT. The industry value is
  `public_sector`, the closest supported enum.
- Platform diagnostics (App Gateway, Key Vault, PostgreSQL) flow as `AzureMetrics` only. The App
  Gateway access-log signal activates once `AzureDiagnostics` rows arrive.
- Control Center shows app-watch results to every signed-in Control Center user. There is no
  per-domain entitlement yet.
