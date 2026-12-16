# Cost Details acquisition

## Scope

Cost Details is an implemented Data Collection pipeline for private,
billing-scope `AmortizedCost` snapshots. It supports multiple Enterprise
Agreement (EA) accounts and Microsoft Customer Agreement (MCA) billing profiles.
Application subscription scope, legacy Cost Management mode and billing lag do
not restrict acquisition.

The pipeline owns source settings, report acquisition, conversion, publication,
retention, flush and progress. Existing VM/CR Usage collectors are unchanged.
There is no planning report, projection builder, reusable loader, ownership
classification or pricing simulation in this slice. Their deferred design is
separate in [ODCR capacity planning](odcr-capacity-planning.md).

## Ownership

The [backend architecture](../architecture/backend.md) and
[frontend architecture](../architecture/frontend-reporting.md) apply:

- Functions own Admin authorization, HTTP adapters and deterministic Durable
  control flow.
- Clients own Azure transport, pagination and external response validation.
- Services own discovery/configuration merging, planning and publication rules.
- Stores own atomic revisions, audit metadata, manifests and physical lifecycle.
- The existing Alpine feature, drawer, toggle and shared actions menu own the
  settings experience. No report model or frontend framework is introduced.

Main implementation owners are
[billing discovery](../../clients/billing.py),
[report transport](../../clients/cost_details.py),
[source settings](../../services/cost_details_settings.py),
[acquisition](../../services/cost_details.py),
[source configuration persistence](../../storage/cost_details_config_store.py),
[snapshot persistence](../../storage/cost_details_store.py), and
[orchestration](../../functions/cost_details_bp.py).
The [Data Collection facade](data-collection.md) owns action dispatch and history.

## Billing sources and access

Discovery uses the backend identity: managed identity in Azure and the configured
local credential during development. Billing roles are separate from application
Admin authorization and subscription/management-group Azure RBAC. See
[billing access installation](../operations/installation.md#4a-grant-billing-scope-access).

- Paginate billing accounts and MCA profiles. Use a complete profile expansion
  when its completeness indicators permit; otherwise enumerate the dedicated
  profile endpoint and deduplicate results.
- EA uses the account's `hasReadAccess` without extra role/permission queries.
  MCA uses the profile's own flag, not an account flag substituted for it.
- Literal `true` means `readable`, literal `false` means `denied`, and a missing
  or null flag means `unverified`.
- MCA role labels require verified assignments and definitions. Include the
  originating scope and account inheritance; cache account role evidence across
  its profiles. Do not infer roles or group membership from read access.
  Optional role-query failures do not themselves make discovery partial or
  prevent enabling a source.
- Merge discovered sources, enabled configurations and retained-source identities.
  Known sources missing from discovery receive a direct access check. HTTP 403
  confirms denial; HTTP 404, transport failures and missing access indicators
  leave access unverified. Disappearance alone never proves revocation.
- Return explicit issues for partial discovery. Total discovery failure is an
  error, not a successful empty list. A genuinely empty discovery remains
  distinguishable from either condition.

Canonical scopes use fixed ARM path casing and preserve discovered account/profile
identifier casing. MCA profile identity uses `systemId`, falling back to `name`.
`displayId` retains the source identifier for presentation. `sourceId` is the
first 24 hexadecimal characters of the SHA-256 of the lowercased canonical
scope; hashes and overlap checks are case-insensitive.
Identifiers are URL-encoded only at the HTTP request boundary. Returned request
scopes are URL-decoded for validation; polling and signed download URLs are not
re-encoded.

Discovery adapts the reference account/profile enumeration flow to application
HTTP/auth helpers; it does not depend on external downloader scripts.
Billing account discovery uses API `2022-10-01-privatepreview`; profile/access/
role calls use `2024-04-01`. Cost Details generation uses `2026-08-01`.
These version identifiers describe the current transport contract.

## Source settings

### Persistence and toggles

Only enabled sources have configuration rows in the existing scheduler
configuration Table. A separate source-settings revision/audit row is updated
atomically with each toggle. It records actor, source, requested enablement and
update time. Removing an enabled row neither resets the revision nor removes
retained source identity.

Source settings are independent of scheduler cadence and pipeline enablement.
All sources may be disabled. Discovery does not persist selections.
Duplicate and overlapping billing scopes are rejected.

Enabling requires a live-discovered source without an explicit read-access
denial. Verified role labels are not required; unverified read access is allowed.
Disabling a known enabled/retained source uses application storage without a
billing request. Toggles do not generate reports, cancel a run or delete data.
A refresh snapshots enabled sources when it plans; changes affect subsequent
refreshes.

### Settings drawer

Admin users open **Settings > Data Collection > Cost Details**. The drawer uses
the existing compact list, toggle and actions controls:

- Show an equal-width EA/MCA badge, source name, muted display ID, toggle and
  shared three-dot actions menu. Do not expose internal source hashes as labels.
  An MCA info tooltip contains the parent account name and ID.
- Show plain-text **App identity role**: verified MCA role names, EA read access,
  explicit denial, or Unknown. Preserve exact scope/role evidence in tooltips.
- Put a warning icon between badge and name for denied/unverified access or an
  unresolved MCA role. Below the metadata, give concise next steps; readable MCA
  sources without an exact role can proceed using verified read access. Do not
  repeat role status or retained-data guidance in this message.
- Omit the generic partial-discovery banner and source access issues already
  represented by source rows. Discovery errors not represented by a row remain
  visible.
- Show retained committed intervals and aggregate compressed Parquet size.
  Use the shared decimal size formatter with at most one decimal place.
  No snapshots means `No data`; unknown size means `size unavailable`, not a
  partial total. Raw staging and retired generations are excluded.
- Enabled toggles have hover/focus disablement help associated with the switch.
  Disabled sources with retained data instead show inline guidance: data remains
  available, normal retention applies, re-enabling resumes future refreshes,
  flush removes data, and an in-progress collection is not cancelled.
- Flush is available in the actions menu only when retained data exists, with
  confirmation and a reminder that enabled sources are collected again.
- Show a source-local spinner during a toggle, disable repeated submissions,
  retain the prior state on failure, reject stale responses and preserve drawer
  keyboard/focus behavior.
- Keep billing-role/backend-identity guidance in an expandable disclosure below
  the list. Read-only retention/finalization policy is collapsed at the bottom.
  Scheduler details remain in the collector's existing info/details view.

## Coverage, refresh and calendar-based finalization

Refresh plans monthly source jobs from enabled configuration and committed
snapshots. Previous months are requested in full; the current month ends at
UTC today. Acquisition does not apply billing lag or consumer lookback.
There is no source-specific refresh or arbitrary backfill API.

Missing retained months and unfinished retained finalization are repaired.
Complete finalized months are skipped. A month finalizes only after successful
full-month publication on or after the configured UTC day in the following
month. Failed preparation, transfer, conversion or publication cannot finalize
a replacement. The atomic root summary owns finalization time/reason;
`calendar-policy` means routine refresh stops, not verified invoice closure or
immutable Azure charges. Current-month data remains refreshable.

Completed reports must contain a valid manifest matching billing scope,
`AmortizedCost` and exact requested UTC boundaries. Date-only boundaries and
equivalent midnight timestamps are accepted; sharing only a date prefix is not
sufficient. Validate format, compression, blob counts and byte totals.

- A validated terminal `NoDataFound` manifest is a successful empty report;
  zero-byte entries are not downloaded.
- Empty publication preserves source/month provenance and requested coverage
  with zero rows/files. A later refresh can replace it with delayed data.
- Bare HTTP 204, contradictory manifests and missing required evidence fail.
  They cannot authorize empty replacement or finalization.
- Pending requests wait without publishing; failed requests preserve committed
  snapshots. Successful preparation receipts are reused within the same run,
  not across fresh refresh generations.

Manifest request boundaries describe the requested period, not proof that all
charges have arrived or that every date has rows. Shard descriptors retain
actual returned row-date bounds. Consumers must not infer invoice closure,
charge completeness or resource history from request metadata alone.
Acquisition never requests future dates, even if Azure accepts a future end
boundary. Corrections to a finalized snapshot require flush and recollection;
automatic invoice-driven reopening is not implemented.

### Retention and initial history

Retain the current UTC month plus `COST_DETAILS_RETENTION_MONTHS` previous full
months. The default and minimum are two previous months. The default is kept in
code, not emitted in initial Bicep settings.

Initial collection and re-enablement acquire missing/unfinished retained months.
Increasing retention makes newly required months eligible for enabled sources;
disabled sources are not backfilled. Requests exceeding the supported
13-month history limit fail explicitly when enabled sources require acquisition.
There is no silent history truncation.

Retention unpublishes expired months for enabled and disabled sources without
billing access, including refreshes with no enabled sources. Physical deletion
uses the reader-safe cleanup lifecycle. Technical staging/retirement lifetimes
do not extend report-visible retention.

## HTTP contract

All routes are Admin-only and reuse shared authentication/error conventions.
Settings and status never return credentials, SAS URLs or raw billing rows.
Angle-bracket values below are placeholders, not real identifiers or timestamps.

### GET /api/data-collection/cost_details/settings

Discovers sources and live-checks access without persisting choices:

```json
{
  "revision": 4,
  "identity": {
    "objectId": "<backend-principal-id>",
    "tenantId": "<tenant-id>"
  },
  "policy": {
    "metric": "AmortizedCost",
    "retentionMonths": 2,
    "finalizationDay": 5
  },
  "discovery": {"status": "complete", "issues": []},
  "sources": [
    {
      "sourceId": "<source-id>",
      "scope": "/providers/Microsoft.Billing/billingAccounts/<account-id>",
      "displayId": "<account-id>",
      "agreementType": "EnterpriseAgreement",
      "accountName": "<account-name>",
      "displayName": "<source-name>",
      "enabled": true,
      "access": {"status": "readable", "roles": []},
      "data": {
        "hasData": true,
        "coverage": [{"start": "<UTC-date>", "end": "<UTC-date>"}],
        "lastUpdated": "<UTC-timestamp>",
        "parquetBytes": 142600000
      }
    }
  ]
}
```

`policy` is read-only. MCA sources use `agreementType:
MicrosoftCustomerAgreement` and scope
`/providers/Microsoft.Billing/billingAccounts/<account-id>/billingProfiles/<profile-id>`.
Each verified role has `name`, originating `scope` and Boolean `inherited`.

Coverage is a list of committed intervals, not a min/max range hiding gaps.
`parquetBytes` sums published retained snapshot summaries only; it is `null`
when any contributing summary lacks size metadata. Known empty reports are
zero bytes with `hasData: true`; no snapshots means `hasData: false`,
empty coverage, null update time and zero bytes. Size reads do not list blobs
or scan Parquet.

`discovery.status` is `complete` or `partial`; issues carry code/message and
source/scope context where known. Access is `readable`, `denied` or `unverified`.
Azure billing denial is evidence in this response, not an application Admin
authorization failure.

### PATCH /api/data-collection/cost_details/settings

```json
{"sourceId": "<source-id>", "enabled": false, "expectedRevision": 4}
```

Successful response:

```json
{
  "revision": 5,
  "sourceId": "<source-id>",
  "enabled": false,
  "updatedAt": "<UTC-timestamp>"
}
```

Exactly these request fields are accepted. Use the returned source-settings
revision for the next update; it is independent of scheduler-config revision.
Stale revisions fail rather than overwriting another update. An unlisted known
source must be rediscovered before enabling; disabling does not require that
discovery.

### Refresh and flush

`POST /api/data-collection/cost_details/refresh` with `{}` refreshes enabled
sources and repairs retained history.

`POST /api/data-collection/cost_details/flush` accepts an empty body or `{}`
for full flush, or `{"sourceId":"<source-id>"}` for one known enabled/retained
source. No other request fields are accepted for flush.

Both use the existing dispatcher/action/history path and return:

```json
{"status": "started", "instanceId": "<durable-instance-id>"}
```

Flush requires no Azure billing access, does not change source or scheduler
enablement, and does not invoke a builder or delete projections. It first
unpublishes matching acquisition inputs and fences stale writers, then performs
bounded cleanup, including abandoned uncommitted uploads. Reader pins can defer
physical deletion.

### Status, history and scheduler configuration

Existing envelopes and pagination are unchanged:

```http
GET /api/data-collection
GET /api/data-collection/cost_details/status
GET /api/data-collection/cost_details/run-history?limit=20
PATCH /api/data-collection/cost_details/config
```

Collector-specific coverage/outcomes belong under `detail`; normalized progress
belongs under `progress`. History uses `limit`/`after`.
Scheduler PATCH still accepts `enabled`, `frequencySeconds`, `anchorSeconds`
and `expectedRevision`. Resetting scheduler defaults does not reset sources.

Errors use `{"error":"<code>","message":"<explanation>"}`:

| HTTP status | Meaning |
| --- | --- |
| 400 | Invalid body, fields or values |
| 403 | Application authorization failure |
| 404 | Unknown pipeline/source |
| 409 | Stale revision, operation busy, unavailable live source or explicit denial when enabling |
| 503 | Unavailable dependencies or failed discovery |

## Storage, publication and lifecycle

The configurable Blob container defaults to `cost-details-preview`; internal
objects use the `cost-details-preview/` prefix. Version 2 manifests use:

- `current.json`: authoritative published source/month summaries, generation and
  retirement queue.
- `plans/<generation>.json`: fixed work plan.
- `runs/<generation>/<sourceId>/<month>/`: private receipts, staged CSV,
  conversion checkpoints, Parquet, bounded metadata pages and month manifest.

Acquisition preserves all returned rows and source columns, including duplicate
charges, signed corrections, resource-less financial rows and subscriptions
outside application scope. Date is stored as Arrow `date32`, known numeric
columns as `float64`, and remaining columns as strings. Invalid schemas,
unparseable dates and non-finite numeric values fail explicitly. No business
filtering, charge deduplication or ownership interpretation occurs.

### Bounded processing

Transfer fetches up to eight 64 MiB ranges concurrently per activity. Ranges
must agree on source ETag and exact lengths. Blocks are staged in byte order;
the last block commits only after its predecessors. Failed windows do not
advance checkpoints. Ownership is rechecked after network waits.

Conversion completes a logical CSV record within a roughly 32 MiB input budget
or 50,000 rows, with 8 MiB record/field limits and 2 MiB staged reads. It writes
Snappy Parquet with 8,192-row groups, combining subscriptions/dates rather than
creating one file per subscription/resource. Deterministic checkpoints make
retries idempotent.

Completion reads bounded pages of at most 100 conversion checkpoints, validates
source/output row accounting and sums nullable shard-byte metadata without
double-counting retries. Missing size metadata stays unavailable rather than
becoming a partial total. These transfer/file choices are measured local
defaults, not Azure throughput or worst-case memory guarantees. Changing block
size requires a fresh generation.

### Publication

All planned month replacements for one source publish together through one
ETag-conditional root-pointer replacement. Different successful sources publish
independently. Any failed month withholds that source's planned replacements;
its previous committed snapshots remain usable, or it remains unavailable if
none exist. Incomplete staging is never exposed.

The root preserves per-source/month provenance, requested intervals, row/file/
byte counts and finalization metadata. Immutable month manifests and shard pages
retain conversion and returned-row coverage evidence. Global min/max status
dates do not replace per-snapshot coverage.

### Reader safety and cleanup

A storage reader acquires `CostDetailsStore.pin_snapshot` before opening a
published month manifest, renews its 60-second lease during long reads and
releases it afterwards. Retirement acquires the same exclusive lease, removes
the manifest entry point, then deletes files in bounded steps. Busy readers
defer deletion and produce cleanup-pending status. New readers reread the current
pointer when a retired manifest is unavailable; readers stop if renewal fails.
This pin serializes readers of one snapshot; it is not a reusable loader.

Successful raw/private/checkpoint staging is removed after publication.
Unreferenced failed staging and saved plans expire after 48 hours during a
subsequent refresh. Cleanup also recovers leftover published staging and
enumerates uncommitted-only blobs. It protects the active generation and
published/retired snapshots. There is no independent cleanup timer.

Refreshes plan from committed snapshots, not completed unpublished staging from
older runs. A successful month withheld by another failed month is reacquired
on the next refresh. Expired signed URLs fail the affected work; a subsequent
refresh requests a new report. No compatibility migration or relabeling of
different cost bases is performed.

## Operation gating

The registry's optional shared exclusive operation gate is currently used only
by Cost Details; existing per-pipeline claims and unrelated collector behavior
remain intact. Manual and scheduled refresh, full flush and targeted flush all
use the atomic gate reservation before Durable launch.

Scheduled contenders skip; manual contenders return Busy. Gate ownership spans
the operation, including cleanup and Durable continuations. Activities check
pipeline and shared-gate ownership before acquisition/mutation. Generation
fences and conditional pointer writes still protect against late/stale writers.

Launch failure, completion and terminal-instance reconciliation release confirmed
owners. An ambiguous unbound launch fails closed: stop the affected writer,
verify Durable instances and reconcile only a confirmed orphaned claim.
There is no timeout that admits a potentially concurrent writer.

## Progress, status and recovery

One estimated workflow-completion percentage uses fixed, equal-weight planned
source/month jobs, excluding unchanged finalized snapshots:

| Phase | Weight | Measurement |
| --- | --- | --- |
| Preparation | 10% | Completed preparation; polling invents no time-based progress |
| Download | 45% | Completed bytes / manifest bytes across parts |
| Conversion | 40% | Consumed source bytes / source bytes |
| Finalization | 5% | Validation, publication and cleanup boundaries |

The percentage is the average of per-job fractions, not a duration prediction.
Failed jobs retain their last fraction while other jobs proceed. Retries and
continuations preserve the fixed denominator and byte checkpoints.
Empty reports avoid division by zero. Display stays below 100% until the whole
run and cleanup succeed; no-work uses `no_work`, not fabricated progress.

The existing tooltip contains source/month/phase/part and available byte counts.
The backend uses the shared decimal size formatter; the frontend displays its
label verbatim. Keep published-data-ready and cleanup-pending/failed distinct.
Run history preserves achieved failure/partial progress. Parent continuation
occurs after 64 transfer/conversion steps; manifest assembly, cleanup and flush
also continue with bounded checkpoints.

Durable activities retry transient execution failures. Report polling is bounded
to 720 pending responses and a 24-hour wait budget; consecutive throttles have
their own retry limit. No run exposes raw responses, bearer tokens or signed
URLs in progress, history or error summaries.

## Configuration

| Setting | Default | Behavior |
| --- | --- | --- |
| `COST_DETAILS_RETENTION_MONTHS` | 2 | Previous UTC months; minimum 2 |
| `COST_DETAILS_FINALIZATION_DAY` | 5 | Following month's UTC day; valid 1-28 |
| `COST_DETAILS_BLOB_CONTAINER` | `cost-details-preview` | Private acquisition container |

Invalid overrides fail explicitly. There is no metric selector or acquisition
billing-lag setting. Source settings do not inherit `COST_MANAGEMENT_*` billing
scope/method choices. See the [environment reference](../operations/environment-variables.md)
and [installation guidance](../operations/installation.md).

## Validation and operational limits

Owning-layer tests cover discovery/access/roles, revisions/concurrency, row
preservation, independent publication, empty/delayed reports, retention,
calendar finalization, flush, gate recovery and progress.

Opt-in validation uses synthetic inputs and isolated resources:

- `COST_DETAILS_TEST_BLOB_ENDPOINT`: loopback Azurite endpoint for
  `tests/integration/test_cost_details_azurite.py`.
- `COST_DETAILS_DURABLE_TEST=1` plus that endpoint: real local Functions/Durable
  dispatch, claims, history, publication and flush in
  `tests/integration/test_cost_details_durable.py`.
- `COST_DETAILS_BENCHMARK=1`: bounded transfer/conversion/file-choice benchmark in
  `tests/integration/test_cost_details_benchmark.py`; no Azure calls.
- `build-function-package.ps1 -Engine WSL`: Linux/Python package build, default
  test suite, compilation and packaged Function discovery.

`azure-storage-queue` is development-only: the isolated Durable integration test
uses it to delete its own task-hub queues during teardown. Application Python
code does not use this SDK; the Functions host manages production Durable queues.

Local validation does not certify Azure-hosted worker execution, managed-identity
billing grants, storage latency, signed-URL lifetimes or worst-case report memory.
Pre-availability billing responses require live observation at an appropriate
time. There is no known requirement to add acquisition lag or weaken manifest
validation. Customer records, identifiers, HARs, test-session names and
customer-derived timings/population statistics do not belong in this contract.

## Deferred work

Not implemented by this slice:

- Business-neutral projection builder, reusable loader, planning report,
  ownership classification and pricing simulation. Their design remains in
  [ODCR capacity planning](odcr-capacity-planning.md#deferred-builder-and-loader).
- Invoice-based closure, automatic reopening and arbitrary source backfill UI
  or source-specific refresh API.
- Cross-run reuse of completed unpublished acquisition, overlapping preparation/
  download/conversion stages and Durable history/activity-count optimization.
- Complex indexes, persisted report summaries and replacement of existing Usage
  collectors.

Future consumers must enforce authorized resource scope at read time and use
committed source provenance. Acquisition does not trigger them or remove their
outputs. Their introduction is not implied by the operation gate or storage pin.
