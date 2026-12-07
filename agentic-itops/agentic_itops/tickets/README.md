# Action tickets (Story 93 prototype)

A separate portal (`app-tickets-<suffix>`) that turns the agents' findings
into action tickets. It adds no new agents and does not change the worker.

- **Derived, not stored.** `derive.py` rebuilds the tickets from review SQL
  (`list_incidents`) on each request, with a 60 s cache. Ticket IDs are
  deterministic, so re-deriving never creates duplicates.
- **State stored locally.** Status, owner and notes live in SQLite at
  `ITOPS_TICKETS_DB` (default `/home/data/tickets/tickets.db`).
  This is a single-instance prototype.
- **Nothing is executed.** Commands are deterministic suggestions from
  `commands.py`. For OT assets, where the industry-signal-pack flags the
  OT boundary, the ticket shows an escalation checklist only.

| Kind | Mode | Source (existing agent output) | Rule |
|---|---|---|---|
| `reactive` | reactive | remediation-planner plan, industry-signal-pack, incident-comms | 1 per `watch-investigation-*` incident; `done` once closed or a postmortem exists |
| `postmortem-action` | proactive | postmortem-drafter `actions[]` | 1 per action |
| `knowledge-gap` | proactive | runbook-memory `runbooks: []` + `coverage_gap` | 1 per entity |
| `repeat-pattern` | proactive | triage-dedup / rca across incidents | ≥2 incidents on the same entity within 7 days |
| `alert-hygiene` | proactive | alert-hygiene `recommendations[]` | 1 per recommendation |

Access uses the same Entra sign-in app, roles and review scopes as the
review portal:
- Viewer is read-only.
- Analyst, Reviewer and Operator can update tickets.
- Writes require an `Origin` header and a CSRF token.

The app reads review SQL as the existing `id-review` identity; it does not
write to review SQL.

## Deploy

1. Deploy the infrastructure with `infra/tickets.bicep`:
   ```
   az deployment group create -g <rg> -f infra/tickets.bicep -p @params.json
   ```
   Copy the parameter values from the review app's settings.
2. Add `https://app-tickets-<suffix>.azurewebsites.net/.auth/login/aad/callback`
   as a redirect URI on the sign-in app registration.
3. Zip `deployment.package.sources(root, "review")`, which already includes
   `agentic_itops/tickets`.
4. Run `az webapp deploy --type zip` without `--restart`, then restart the app
   once the Oryx build finishes.

EasyAuth requests `offline_access`, and the page pings `/.auth/refresh`, so
the 1-hour ID token no longer causes 401s during the 8-hour session.

Phase 2, not built: re-invoke agents live for proactive tickets, and export
tickets to ADO or ITSM.
