# Control Center (Story 93 prototype)

The Control Center is a human-readable view of the 24/7 reactive loop. Its dark
styling follows the OpenClaw "Mission Control" reference. The data is synthetic
and operational use is prohibited.

| Page | Shows |
| --- | --- |
| **Dashboard** (`/`) | KPIs (open tickets, investigations over 7 days, agents active, Q&A spend), a 7-day trend, a ticket summary, an agent × hour heatmap and the latest investigations |
| **Agents** (`/agents`) | 9 agent cards: role, LIVE/IDLE/ON DEMAND chip, completion ring, runs over 7 days, last run and the last finding |
| **Conversations** (`/conversations/<id>`) | An investigation storyline (Detected → Triaged → Root cause → Runbook → Plan → Comms → Outcome), then one chat bubble per agent in execution order. Raw JSON and citations are behind **Evidence**. This page also has **Ask the orchestrator** |
| **Tickets** (`/tickets`) | A kanban board (To do / In progress / Done) with move buttons, built from `agentic_itops/tickets` |
| **Monitor** (`/monitor`) | Simulator phase, watch authorization and counts, recent worker runs, the worker budget and the Q&A budget |

Every view is derived deterministically from the stored review results
(`views.py`). Only ticket state and the Q&A ledger are stored, in SQLite under
`ITOPS_CONTROL_DATA_DIR`. The review portal stays the system of record for
accept, close and publish.

## Ask the orchestrator
- The question is grounded only on the investigation record: the agents'
  findings plus earlier Q&A. There are no tools and no telemetry. The system
  prompt forbids OT changes.
- The call uses the Foundry Responses API (`ITOPS_QA_ENDPOINT`,
  `ITOPS_QA_DEPLOYMENT`) and the dedicated identity `ITOPS_QA_CLIENT_ID`, which
  holds Cognitive Services OpenAI User.
- Spending is capped by `ITOPS_QA_MONTHLY_USD` (default 100) and
  `ITOPS_QA_DAILY_QUESTIONS` (default 40). The worst-case cost is reserved
  before each call and then settled to actual usage. This ledger is separate
  from the worker's $200 budget.
- Only the Analyst, Reviewer and Operator roles can ask. Each request needs a
  matching Origin and a CSRF token.

## Build, test, deploy
```powershell
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider tests/test_control_center.py
.\.venv\Scripts\python.exe scripts\package_control.py $env:TEMP\control.zip
az deployment group create -g <rg> -f infra/control.bicep -p @<params>.json
az webapp deploy -g <rg> -n app-control-<suffix> --src-path $env:TEMP\control.zip --type zip --track-status false
az webapp restart -g <rg> -n app-control-<suffix>   # the Oryx build can serve stale code until restarted
```
