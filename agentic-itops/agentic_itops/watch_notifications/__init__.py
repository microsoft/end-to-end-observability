"""Independent, explicitly admitted synthetic notification delivery.

Integration
-----------
``runtime.create_backend(environment, root=None, watch_id=None)`` supplies
``config.watch_id``, ``tick()`` and read-only ``invoke(operation, body)``.
Operations: status, outbox (case_id/after/limit), read_delivery
(delivery_id/after/limit). There are no human or browser mutation operations.
All response data carries watch_id and the three synthetic safety fields.
outbox returns an outbox array; read_delivery returns delivery plus a receipts
array, including attempt_prepared before network submission, dispatch_started,
transport_result, lease_expired and operator_reconciliation records. Each page
has next (opaque 64-hex cursor or null) and truncated; pass next as after.
The entire data object, not merely its array, is bounded to the smaller of the
configured byte budget and MAX_RESPONSE_BYTES-4096. Records are never silently
dropped to meet that limit; an oversized indivisible item fails explicitly.

Both ITOPS_WATCH_NOTIFICATIONS_ENABLED and
ITOPS_WATCH_NOTIFICATION_SEND_ENABLED default false. Scope-specific
configuration and signed workflow URL use ITOPS_WATCH_NOTIFICATIONS_CONFIG_JSON
/ WORKFLOW_URL for pump and ITOPS_WATCH_COMPRESSOR_NOTIFICATIONS_CONFIG_JSON
/ WORKFLOW_URL for compressor. The global build pin is
ITOPS_WATCH_NOTIFICATIONS_BUILD_SHA256. Invalid enabled configuration fails.
No destination exists by default; disabled construction/status/listing requires
no SQL, HTTP, model, or enrollment and admits no backlog.

An enabled authority needs approval/build/scope/output-policy/destination/endpoint
hashes, a <=24-hour window, and policy_version='synthetic-material-v1'.
authority.auth_mode is required: prefer 'oauth_managed_identity', which also
requires tenant_id, managed_identity_client_id and principal_object_id (UUIDs).
For an explicitly approved Anyone trigger, 'anonymous_signed_callback' requires
a signed URL and forbids identity fields except null. It NEVER sends a bearer.
There is no OAuth-to-anonymous fallback. OAuth requests only
https://service.flow.microsoft.com/.default and requires the exact token aud
https://service.flow.microsoft.com/ plus matching tenant/client/object claims.
All identity acquisition is lazy, after admission and dispatch fencing, with
bounded SDK I/O, no credential chain/CLI fallback, and no persisted token.
The runner rechecks current configuration, SQL authority/source pins and the
server-time fence after token acquisition, immediately before the webhook POST;
no SQL transaction remains open during HTTP. Injected runner adapters implement
submit(config, document, *, before_post) and must honor that final guard.
The future operator must explicitly call store.enroll(config) after confirming
the approved Workflows test destination. This snapshots existing revision
sequences and a server-time watermark. Polling only admits new material whose
evidence reference AND material projection time are after enrollment, within
the authority window, and fresh at admission and dispatch. Old references,
previews, unsupported unknown states, source mismatches and routine no-ops are
not sendable. Re-enabling is not an instruction to replay suppressed material.
Policy rotations require another enrollment; retired/revoked authorities cannot
be resurrected. The bounded 64-rotation history requires explicit operational
review before further rotations.

Operator reconciliation additionally requires configured
reconciliation_authority_sha256, exact delivery/attempt/destination/card pins,
and a supplied independent evidence verifier that returns the exact closed
receipt after verifying the workflow run and, for posted, the visible message.
No verifier is supplied by default. An arbitrary boolean is rejected. HTTP 2xx
means accepted, never posted; uncertain submissions never auto-retry. No
exactly-once claim is made. Reconciliation is NOT an acknowledgement of a case.

Deployment registration (parent-owned)
------------------------------------
Register migrations/001_notifications.sql once in the migration ledger; it is
non-idempotent by design and refuses any partially existing notification schema.
SQLite's paired migration is local/offline only. No runtime startup DDL.

Worker SELECT/INSERT: dbo.WatchNotificationPolicies, Enrollment, Decisions,
Outbox, Attempts, Receipts (all with the WatchNotification prefix).
Worker UPDATE: only dbo.WatchNotificationPolicies and dbo.WatchNotificationOutbox.
No DELETE grants. Existing source SELECT grants must cover:
WatchPolicies, WatchRuns, WatchAnalysisPolicies, WatchAnalysisRuns,
WatchAnalysisRevisions, WatchAgentPolicies, WatchAgentRuns, WatchAgentReviews,
WatchAgentAssessments, WatchAgentContexts, WatchOutputPolicies,
WatchOutputCases and WatchOutputRevisions. Enrollment/decision/attempt/receipt
records are append-only; the outbox's immutable body is never updated by code.

The adapter supports HTTPS Workflows webhook test destinations only by explicit
exact-endpoint approval, without redirects, proxies or transport retries. It
does not provision a workflow, configure its tenant/principal allow-list, use
legacy connectors/Graph migration privileges, or verify visible Teams messages.
For Specific users triggers, the operator must independently configure and verify
the service principal object ID, regional OAuth availability, and workflow
owner/co-owner continuity. Production SQL Server and live Teams acceptance
remain independent deployment gates.

Parent-verified Microsoft guidance:
https://learn.microsoft.com/en-us/connectors/teams/#microsoft-teams-webhook
https://learn.microsoft.com/en-us/power-automate/oauth-authentication
https://learn.microsoft.com/en-us/microsoftteams/platform/webhooks-and-connectors/how-to/add-incoming-webhook
"""
