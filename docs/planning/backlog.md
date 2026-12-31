# Backlog

## Status

Deferred planning. Items here are not current architecture or committed
implementation work.

Deferred work across the application. Completed behavior belongs in the relevant
architecture, contract, or operations document rather than in this backlog.

## App scope editing
Move scope configuration out of Function App environment settings and into a
settings table so it can be changed without restarting the Function App.

- Add a **Modify** button to the Scope card in App Settings.
- Open a right-side drawer with **Subscriptions** and **Locations** sections.
- Subscription choices: all accessible subscriptions (show the count), selected
  subscriptions, or selected management groups. Explain that the available scope
  is limited by the Function App managed identity permissions.
- Location choices: all locations or selected locations.
- Add Save and Cancel actions, persistence, validation, and pipeline handling for
  scope changes.

## 1. Resumability (partial-progress checkpointing)
The dataset-state record is persisted **only after a fully successful refresh**
(zero page failures), by `usage_write_state`. If a run is interrupted mid-way
(e.g. only some subs done, or a stream partway through its pages), state is **not**
written, so the next refresh re-plans against the prior coverage window and
re-fetches every work unit (rows are overwritten idempotently, but the Cost
Management queries are repeated).

- Persist partial progress — e.g. advance `coverageEnd` (or record the completed
  work-units / subs) as each work unit finishes, instead of a single write at the
  end.
- On resume, have `resolve_plan` skip subs/days already covered so only the
  remaining work is queried.
- Keep the single final write for the common small-scope case where a whole
  refresh completes in one orchestration.

## Billing report downloads
Cost Details and Price sheet share their download step,
[billing_transfer.py](../../services/billing_transfer.py). A run already continues from its
last finished step after an app restart. These ideas reduce what is downloaded again after
a failure, and matter most on slow connections.

**Smaller loss inside a run.** A step downloads up to 8 ranges of 64 MiB at once and keeps
nothing unless all succeed. On a slow connection, one timeout repeats the whole step, and
progress doesn't move for several minutes.

- Keep the ranges received before the first failed one, and continue from there.
- Use fewer or smaller ranges when the connection is slow, so that progress moves more
  often. Keep the current size on fast connections, such as in Azure.

**Resume a failed run.** A new run uses its own folder and requests, downloads and converts
every report again, including the ones that the failed run had completed. For Cost Details,
this includes the months not published because another month of the source failed.

- Let the next run reuse the finished downloads and converted files of the failed one.
- Reuse them only for the same source, period and format, and only while they are recent:
  the current month changes every day.
- Continue a partial download only while its signed link works and its ETag is the same.
  Otherwise request the report again.
- Cleanup must keep the files that can be reused. Price sheet deletes them at the end of
  each run, and Cost Details after 48 hours.
- A manual refresh must still be able to start from the beginning.

This is separate from [Resumability](#1-resumability-partial-progress-checkpointing), which
is about usage data.

## Error propagation to users
Billing pipelines show the reason of each failure. Activity Log, Zone Mapping and CR
usage still reduce their errors to counts before scheduler history and the UI receive
the result. Preserve bounded, sanitized failure details through the orchestration
result and run-history summary, and expose actionable messages in Data Collection
status/history without leaking tokens or oversized provider responses.

A run where every work unit fails must be `failed`; `partial` is reserved for runs
with at least one successful and one failed work unit. Zone Mapping still reports
`partial` when every subscription fails.

## 2. Cost Management throttling / scale
Empirically measured (2026-08): the binding limit is **request COUNT**, not QPU
and not response size. On a 429, the `qpu-remaining` header shows plenty of budget
while `clienttype-requests-remaining` shows `DefaultQuota:0`, with a
`clienttype-retry-after` counting down ~30-60s. On a 200,
the QPU headers are absent entirely — so `qpu-consumed:1` seen earlier was just a
429-only placeholder, not a real per-query cost. A 1-day, 30-day-daily, and
30-day-monthly query all cost the **same one request** (verified: after one
reset wait of about 40s, all three succeeded back-to-back with no further 429s),
differing only in rows returned: about 10, 400 and 40.

- Prefer `per-billing` for many subs under one billing profile (2 calls total,
  MG scope applied as a `SubscriptionId` filter).
- **Fetch the widest window in a single call.** Per-day chunking is
  counter-productive: it multiplies request count against the exact quota that
  binds. Keep `COST_MANAGEMENT_TIME_CHUNK_DAYS=0`.
- Monthly granularity is unusable for per-day uptime (returns `BillingMonth`
  buckets); always use `Daily` for multi-day windows.
- **TODO — `continue_as_new`:** for very large scopes the orchestration history
  grows one entry per page; add `continue_as_new` checkpointing (carry the
  current work-item index + nextLink) once page counts get large enough to
  bloat history. Not needed yet.
- **TODO — progress %:** parked. When added: cumulative rows / (RG VM count ×
  days), clamp ≤99%, snap to 100% at real end via `set_custom_status`.

## 4. Locations / meter regions
`SCOPE_LOCATIONS` is [applied when reading](../specs/app-scope.md#location-scope-enforcement).
CR usage collects every location, because Cost Management uses billing region names
(for example, `EU West`) instead of ARM location codes (for example, `westeurope`).

- Convert ARM locations to billing regions, to collect less data. It must not change
  what a report exposes.

## 6. Azure deployment
**Entra and Easy Auth automation.** The app registration, admin consent and federated
credential are not ARM resources, so the Deploy to Azure button can't create them. They
follow the manual [Easy Auth setup](../operations/easy-auth-setup.md).

**Code deployment from the template.** Options:

- `sites/extensions` `onedeploy` with `packageUri` (a released ZIP) and
  `remoteBuild:true`;
- Deployment Center `sourcecontrols` (Oryx build from a fork), for a true one-click
  installation;
- GitHub Actions, for later updates.

A `waitForOneMinute` deployment script can let role assignments propagate.

**Networks without public outbound.** Some organizations forbid public outbound from
the VNet (no NAT or egress). The private profile covers inbound access and storage, but
the collectors still call `management.azure.com` (ARM and Resource Graph), and there is no
Private Link for ARM. Document the required outbound, and allow it through egress or a
supported private path, or gate the features that need it. This is the open question.

## 7. Business Context scheduled-refresh notifications
Avoid filling Notification history with routine Business Context refreshes that
run every 15 minutes. Scheduled runs that found nothing to do are already hidden.
Keep successful scheduled refreshes in status metadata, telemetry, and logs rather
than creating retained user notifications.

- Continue showing manually started Business Context Refresh and Flush
  operations in the Notifications pane and history.
- Show a scheduled refresh while it is actively running only if operational
  visibility is useful; do not retain it after routine success.
- Retain scheduled refreshes that fail, publish partial stale results, or leave
  Business Context stale so administrators can inspect their diagnostics.
- Keep field-level outcomes summarized under the refresh operation rather than
  creating one notification per Context field.

## 8. Cache provenance + L1-bypass on ODCR coverage/usage responses
The ODCR coverage (`/api/odcr/coverage`) and usage (`/api/odcr_usage/list`)
endpoints already emit a per-step `Server-Timing` header for troubleshooting.
Extend that diagnostics surface with cache provenance and an opt-in L1 bypass so
callers can see and control where each snapshot-backed step's data came from.

Only the four blob-snapshot-backed lookups support provenance; the Resource
Graph / ARM / Table steps are always live and the CPU steps have none:

- `app_scope` — `storage/reference_data_store.py` snapshot (L1 TTL fast-path /
  L2). Selected-subscriptions mode reads no snapshot (report `config`).
- `zone_mapping_lookup` — `storage/zone_mapping_store.py` snapshot (L1 etag / L2).
- `compute_sku_lookup` — `storage/compute_sku_store.py` snapshot (L1 etag / L2).
- Business-context part of `request_dimensions_enrichment` —
  `storage/subscription_context_store.py` snapshot (L1 etag / L2).

**Provenance (item 1):** classify each snapshot read as `l1` (in-memory, no blob
I/O — only `reference_data_store` has a TTL fast-path that avoids I/O),
`l2_revalidated` (etag `get_blob_properties` matched cached content, no
download), `l2_download` (full blob download + decode), or `absent`. The branch
points already exist in each store's `open_snapshot`/`_snapshot`; the work is
threading the classification up through the service wrappers (`resolve_app_scope`,
`zone_mapping.pipeline.get_mappings`, `compute_skus.pipeline.enrich_vm_rows`, and
the business-context enrichment) to a new response header (for example
`X-Cache-Provenance: app_scope=l1, zone_mapping_lookup=l2_download, ...`) without
disturbing the stores' many other internal callers.

**L1 bypass (item 2):** parse a request header (for example `Cache-Control:
no-cache` or `X-Cache-Bypass: l1`) and thread a `bypass_l1` flag down the same
call chain. In `reference_data_store` this skips the TTL short-circuit so the
etag check always runs; in the etag-only stores it must also skip the
etag-match short-circuit to force a fresh download. Caveat: "ignore L1" forces a
blob round-trip but still returns the same content when the published generation
is unchanged — it cannot bypass the published snapshot itself (only a pipeline
republish changes the data), and the already-live steps are unaffected.

Both parts share ~80% of the work (the same threading channel through the four
lookups); do them together. Choose a threading mechanism (return tuples vs. a
per-request context object) that does not change the stores' other callers.
