# ODCR capacity planning

## Status and purpose

The [Cost Details acquisition pipeline](cost-details-collection.md) and the
independent VM-category projection builder, storage and loader are implemented
and locally validated. Azure-hosted validation is deferred; local completion is
not production certification.

Slice 3 implements the authorized current-inventory and historical-consumption
report described under [planned historical report](#planned-historical-report).
It is not a pricing simulator. Local/synthetic verification and remaining gaps
are recorded below; Azure-hosted validation remains deferred. Sizing, pricing
and other parked ideas remain under [deferred work](#deferred-work).
Acquisition, Coverage and Usage behavior is unchanged.

The concurrent-read pre-push blocker is locally resolved by
[intermediate Slice 4](#intermediate-slice-4-projection-concurrent-reads):
lease-free projection readers and 24-hour retirement grace within existing
refresh cleanup, without a separate maintenance operation. Two independent
synthetic report processes now both succeed. Intentional admin flush may
interrupt reads. Original Slice 3 measurements below remain historical
evidence; Slice 4 does not advance the deferred sizing/pricing roadmap or
certify Azure-hosted behavior.

The product goal is to estimate protected capacity and the incremental cost of
holding On-demand Capacity Reservations (ODCR). Physical-capacity guarantees
are distinct from Reserved Instance (RI) and Savings Plan (SP) discounts.
The intended journey is **Coverage -> Plan -> Usage**: record protection needs,
plan capacity, then measure actual unused reservations after deployment.

## Projection builder and loader

### Ownership and operation

The pipeline ID is `cost_details_projection`. Settings > Data Collection exposes
its schedule, refresh/flush, details and run history as an independent row.

- The five-minute schedule defaults to disabled; an administrator enables it.
- Manual refresh works while the schedule is disabled. Neither acquisition nor
  projection has a feature-activation dependency.
- Acquisition and builder enablement are independent. Retained committed
  snapshots remain valid inputs even when acquisition is disabled.
- Both pipelines claim the `cost_details` shared exclusive operation gate and
  their own pipeline claim. This protects writers, not concurrent readers.
- Acquisition never invokes the builder. Source/full acquisition flush and
  retention do not cascade into projection deletion. The next successful build
  reconciles the complete committed input set.
- Builder-only flush clears its output and processed-input state, not upstream
  snapshots or source/scheduler enablement.

Existing application Admin authorization applies to Data Collection actions.
The [Data Collection contract](data-collection.md) owns dispatch, claims,
configuration and history. Implementation owners are the
[builder](../../services/cost_details_projection.py),
[schema](../../services/cost_details_projection_schema.py),
[store](../../storage/cost_details_projection_store.py),
[loader](../../services/cost_details_projection_loader.py) and
[Durable adapter](../../functions/cost_details_projection_bp.py).

### Selection and schema

The builder validates source evidence, selects exactly
`MeterCategory = "Virtual Machines"` and omits that selector from saved output.
The comparison is case-sensitive and does not trim whitespace. Null, empty,
differently cased and whitespace-modified values do not match.

There are no other service, ARM-type, charge, pricing-model, ownership,
authorization or inventory predicates. Selected refunds, signed corrections,
duplicate rows, Spot, unknown pricing models and resource-less financial rows
remain intact. Acquisition and its reusable evidence reader remain unfiltered.
No rows are aggregated, sorted or deduplicated.

Schema and transformation versions are both 3. Source column names are matched
case-insensitively:

| Canonical field | Accepted source column names | Arrow type / nullability |
| --- | --- | --- |
| Date | Date, UsageDate | date32, non-null |
| ResourceId | ResourceId, InstanceId | string, nullable; empty becomes null, IDs lowercased |
| Quantity | Quantity, ConsumedQuantity | float64, nullable |
| UnitOfMeasure | UnitOfMeasure, Unit | string, nullable |
| CostInBillingCurrency | CostInBillingCurrency, Cost | float64, non-null |
| BillingCurrency | BillingCurrency, BillingCurrencyCode, Currency | nonblank string, non-null |
| PricingModel | PricingModel | string, nullable |
| Term | Term | string, nullable; source column optional |
| ChargeType | ChargeType | string, nullable |
| AdditionalInfo | AdditionalInfo | string, nullable; source column optional |
| Tags | Tags | string, nullable; source column optional |

Selected rows also carry values extracted from that native text, so consumers
never parse it or depend on the billing agreement type:

| Extracted field | Source key |
| --- | --- |
| AksPoolName | Tags `aks-managed-poolName` |
| AksClusterName | Tags `aks-managed-cluster-name` |
| AksClusterResourceGroup | Tags `aks-managed-cluster-rg` |
| VmName | AdditionalInfo `VMName` |
| EvidenceConflicts | Comma-separated names of the extracted fields above that hold several different values |

All are nullable strings. Keys match case-insensitively; values are trimmed and
lowercased. Only top-level keys count. Tags are accepted with or without outer
braces. A conflicting field is null and listed in `EvidenceConflicts`, so it is
never mistaken for missing evidence or resolved by picking a value. A present
non-string value becomes an empty string. Missing keys and invalid text are
null. These are literal values, not ownership decisions: matching them to
current resources remains a report-time rule. Extraction runs only on selected
rows and adds no validation failures.

`MeterCategory` is required input with nullable string values. All output source
columns except `Term`, `AdditionalInfo` and `Tags` must exist even when their
values may be null. Verified empty acquisition snapshots need no fabricated
schema file. ISO and MM/DD/YYYY dates are accepted.

Multiple aliases must agree after typed normalization. Missing required columns
or values, conflicting aliases, malformed types/dates, non-finite numbers and
row/file accounting mismatches fail the entire build. Validation applies to
**all source rows before selection**, including excluded rows. No partial
replacement is published; the previous generation remains served on failure.

Original quantity/unit, pricing-model/term and intact Tags/AdditionalInfo strings
are preserved. Missing quantity differs from zero; missing cost/currency is an
error. This layer performs no unit conversion, term interpretation, ownership
classification, analytical sums or currency conversion. Float64 costs,
quantities and tiny signed residuals are not display-rounded. Exact decimal
arithmetic, if required later, must start at acquisition.

### Reconciliation and provenance

Each refresh captures the complete committed source/month set plus enabled-source
settings/revision through the
[Cost Details evidence reader](cost-details-collection.md#committed-evidence-reader).
The builder treats input descriptors and cursors as opaque; acquisition storage
owns physical manifests, page positions, decoding and pins.

Reconciliation compares input identity, source settings, schema/transformation
versions and output existence:

- Changed contributions rebuild; valid unchanged contributions are reused.
- Unchanged output descriptor pages and file lengths are checked.
  Missing/truncated output causes rebuilding when input remains available.
- Removed inputs disappear from the next successful generation. Empty input
  replaces old output with an available empty generation; it does not resurrect
  previously flushed contributions.
- Failed root, configuration or input reads are errors, never authoritative
  deletions. Retained snapshots from a failed acquisition source remain usable.
- Zero-match source/months retain provenance and coverage with zero rows/files.
  No projected rows is not evidence that a source did not participate.
- Coverage and freshness describe the derived generation actually served,
  never a newer acquisition generation that has not been projected.

The builder publishes one logical dataset only after all contributions succeed.
It does not promise one physical file or cross-file compaction. Disabled,
blocked or failed builds can leave an older projection available after upstream
changes; consumers must use the served generation's metadata.

### Storage, publication and lifecycle

Projection shares the private `COST_DETAILS_BLOB_CONTAINER` with acquisition,
under a separate `cost-details-projection/` prefix:

| Object | Purpose |
| --- | --- |
| `current.json` | Conditional served-dataset pointer, operation generation fence and retirement queue |
| `runs/<runId>/checkpoint.json` | Restartable reconciliation/build/cleanup state and opaque input cursor |
| `runs/<runId>/manifest.json` | Immutable reader entry point with versions, AmortizedCost, complete input summaries, source settings and contribution descriptors |
| `runs/<runId>/contributions/<sourceId>/<month>/pages/` | Output shard descriptors and selected date/row/byte bounds |
| `runs/<runId>/contributions/<sourceId>/<month>/parquet/` | Multi-subscription projected Parquet files |

Valid reused contributions can outlive the generation that wrote them.
Enabled sources without snapshots, committed empty snapshots and retained
disabled-source snapshots remain distinguishable in metadata.

Generation manifests are create-only. Duplicate publication attempts reuse the
first committed payload and publish that exact payload through the conditional
root update. Ownership checks and root ETags fence stale writers; Durable
continuations retain the same operation identity.

Projection readers independently select and validate an immutable generation
without acquiring or renewing reader leases. Publication copies the replaced
dataset into the root retirement queue with `retiredAt`; it does not modify
that generation's immutable manifest. Normal refresh cleanup waits at least
24 hours from the pointer replacement before removing the retired manifest
and deleting at most 100 blobs per step. Contributions referenced by current
or other retained generations remain protected, regardless of file age.

Intentional admin projection flush immediately unpublishes output and begins
bounded resumable deletion, bypassing retirement grace and not waiting for
readers. Interrupted reads fail normally. Acquisition reader leases are
unchanged.

Unreferenced staging/checkpoints expire after 48 hours during refresh. Flush
can reclaim staging last modified before the UTC second in which that flush
started. Blob timestamps have whole-second precision, so same-second staging
is conservatively retained. Cleanup rejects a changed live generation, protects
its staging and uses the persisted cutoff so a delayed duplicate cannot delete
successor staging. There is no independent cleanup timer.

### Bounded processing

Each logical step validates one output page, projects one acquisition shard or
advances a metadata/cleanup checkpoint. An activity executes up to 16 sequential
reconciliation steps with a 20-second budget checked between steps. Every
successful step persists its checkpoint and rechecks ownership. Publication,
cleanup and completion boundaries end the activity. One slow shard can exceed
the time budget; this is not a hard activity-duration limit.

An activity caches only its checkpoint, one input-manifest pin/manifest and the
current input descriptor page. Switching inputs or leaving the activity releases
protection; retries reacquire it from persisted state. Ownership assertions
remain fresh reads of pipeline/shared-gate claims and the generation fence.
The orchestrator continues as new after 64 step activity calls.

| Bound | Current implementation |
| --- | --- |
| Immutable Parquet download | Sequential ETag-conditioned reads of at most 8 MiB into a temporary file |
| Acquisition-input reader renewal | Before/after bounded network reads and during output upload; projection consumers acquire no reader lease |
| Arrow batch / output row group | At most 8,192 rows |
| Row-group byte target | Approximately 16 MiB Arrow data, checked after a bounded piece |
| Output upload | At most 2 MiB buffers; sequential blocks for larger files |
| Output file population | At most one projected file per input shard; no file for an empty selection |

A piece can exceed the soft Arrow-byte target and slices can retain their input
buffers. Coalescing never spans input files or activity checkpoints. Tail groups
are written only after successful input completion. Truncated reads, changed
ETags and lost acquisition-input leases fail explicitly. Files are disk-backed, not buffered whole
in RAM. Processing has no prefetch or per-file concurrency. Changes to physical
read/row-group sizes do not change versions or repack valid unchanged output.
File-count reduction currently comes from larger acquisition files.

### Loader contract

`CostDetailsProjectionLoader.open(start, end, columns=None)` is an internal
context manager. Dates are inclusive and ordered; columns default to all sixteen
fields or must be a nonempty unique subset of them.

The read exposes read-only `available`, immutable typed `metadata` and
`batches()`. No raw manifest, Blob path/prefix, shard/page descriptor, cursor,
lease or storage client is part of the consumer contract.

| Public type | Fields |
| --- | --- |
| `ProjectionMetadata` | `generation` (opaque served identity), `published_at` (datetime), `cost_basis`, `source_settings_revision`, `enabled_source_ids` (tuple), `snapshots` (tuple of `ProjectionSnapshot`) |
| `ProjectionSnapshot` | `source_id`, `billing_scope`, `source_generation` (opaque input identity), `month` (first-of-month date), inclusive `start`/`end` dates, source `published_at`, `finalized_at`, `finalization_reason`, `input_row_count`, selected `row_count` |
| `ProjectionBatch` | `records` (Arrow RecordBatch), `snapshot` (the corresponding `ProjectionSnapshot`) |

Source timestamps/finalization evidence can be None when unavailable; no
freshness or calendar closure is fabricated. Coverage and counts describe the
complete committed source/month, not just the requested date range. There is
one snapshot per contribution, including empty inputs and zero-match selections.
Enabled source IDs are captured with the served generation and include sources
without snapshots; snapshots can also belong to retained disabled sources.
Source participation must not be inferred from returned batches.

`metadata` is None only when no dataset is available. An available empty
generation has metadata and no batches. Dates/columns select rows, not coverage
metadata. The loader prunes non-overlapping shard dates and filters in batches.

```python
with CostDetailsProjectionLoader().open(start, end, columns=["Date", "Quantity"]) as read:
    if read.available:
        coverage = read.metadata
        for batch in read.batches():
            source_id = batch.snapshot.source_id
            records = batch.records
```

Consumers use logical coverage/provenance only; backend layout, decoding and
retirement handling remain private. Immutable manifest contents and the stored
schema are unchanged; `retiredAt` belongs only to the private root queue.

Consume batches within the context. A missing manifest before yielding the read
allows up to three generation-selection attempts. Failure after yielding aborts
instead of switching generations or replaying records. A persistently missing
published manifest is an error, not unavailable data. Incompatible published versions/cost basis require projection
refresh, not acquisition refresh. Checkpoint version guards prevent resuming
incompatible transformations; compatible stored input positions are decoded by
storage.

The loader performs no inventory authorization, ownership interpretation,
zero-filling or aggregation. Future report callers must enforce consumer scope
server-side before exposing data.

### Progress and recovery

Progress gives source/month contributions equal weight: processed/validated
shards account for 95%, publication/cleanup reaches 98%, and successful completion
records 100%. Updates occur at activity boundaries; this is workflow completion,
not elapsed-time prediction. Rebuilding missing output does not regress the
attained fraction. No-work has no fabricated completion percentage.

History distinguishes build failure, published-data readiness and deferred/failed
cleanup. Failed builds preserve old served data; cleanup failure can leave new
data ready with partial status. Waiting for retirement grace is not a failure:
refresh completes as `completed` or `no_work` with `cleanupPending=true`.
Retry failed cleanup through the standard refresh path.

## Validation and supporting evidence

### Automated and local integration coverage

Focused tests cover aliases/nullability, signed/tiny float64 evidence, exact
selection, invalid excluded rows, zero-match contributions, input accounting,
reconciliation/reuse/removals, empty inputs, missing outputs/pages, versions,
atomic publication, stale writers, concurrent projection reads, retirement grace,
disruptive projection flush, acquisition lease loss, checkpoint retry, opaque cursor binding,
acquisition pin/cache lifetime, operation gates,
continuations, progress and history.

Consumer-boundary tests verify immutable typed coverage, captured source
participation, empty/zero-match provenance, and unchanged public results after
physical file/manifest relocation. The real Durable consumer and performance
fixture use the same public types rather than storage descriptors.

Deterministic interleaving tests cover duplicate publication with different
timestamps and delayed flush ownership handoff before GC or during listing,
including same-second Blob timestamps. They verify the served manifest agrees
with its pointer and successor checkpoint/Parquet survive.

| Opt-in | Coverage |
| --- | --- |
| `COST_DETAILS_TEST_BLOB_ENDPOINT` | Isolated loopback Azurite independent-client reads, retirement grace and disruptive projection flush in `tests/integration/test_cost_details_projection_azurite.py` |
| `COST_DETAILS_DURABLE_TEST=1` plus that endpoint | Isolated real local Functions/Durable acquisition -> independent projection -> loader, no-work, flush and history in `tests/integration/test_cost_details_durable.py` |
| `COST_DETAILS_PROJECTION_BENCHMARK=1` | Cold child process and disk-backed Blob transport in `tests/integration/test_cost_details_projection_benchmark.py` |

These checks pass. Consolidated backend/frontend and Linux-package results are
recorded in [Data Collection validation](data-collection.md#validation).
Tests use isolated resources and do not require a live billing refresh.

### Synthetic performance evidence

The fixture has 1.2 million source rows, three billing sources, two months,
1,000 subscriptions and 300,000 resource identities. The full case selects every
row; the sparse case selects every seventeenth row. All eleven output fields are
loaded. Both use 39 logical steps in five bounded activity calls.

| Measure | Full selection | Sparse selection | Budget |
| --- | ---: | ---: | ---: |
| Selected rows | 1,200,000 | 70,590 | Fixture |
| Build seconds | 5.683 | 3.027 | <=60 |
| Full load seconds | 1.780 | 1.010 | <=15 |
| Combined process peak MiB | 258.5 | 222.1 | <=512 |
| Build Blob operations / downloads | 285 / 151 | 285 / 151 | <=300 operations |
| Load Blob operations / downloads | 76 / 50 | 76 / 50 | <=100 operations |
| Load bytes | 40,542,610 | 2,775,682 | Recorded, not a threshold |

All budgets passed. These synthetic checks measure processing and bounded
buffers, not Azure latency, report response time or representative compression.
The environment is shared; timings are budget observations, not controlled
before/after speedup claims.

### Evidence relevant to future interpretation

The following non-identifying findings constrain the report design; they are
not additional implemented builder rules:

| Evidence | Consequence |
| --- | --- |
| EA/MCA alias and term representations differ; examples include EA `12`/`36` and MCA `1Year`/`3Years` | Preserve native terms; normalize explicitly at report time. Absence of one pricing bucket in a sample does not mean unsupported. |
| EA `Tags` omit the outer JSON braces (`"key": "value","key2": "value2"`); other exports can include them. EA `AdditionalInfo` is a braced object | Projection keeps the native string and extracts the needed values from either form without knowing the agreement type. Text that is still invalid stays missing evidence. |
| Sample compute quantities used `1 Hour`, but the contract permits other units | Use dimensional conversion, not a universal one-hour assumption. |
| Native Azure historical zone placement was not established; documented `AvailabilityZone` describes deprecated AWS-connector metadata | Do not infer native Azure zones from that field or silently copy current zones backward. |
| AVD rows can mix marked/unmarked `EmittingService = WVD` evidence, including unmarked history before the first marker | Do not propagate classification arbitrarily backward or infer ownership from names/BYOL. |
| ARG AVD registrations can lack visible VMs; VM IDs and incarnation GUIDs are separate links | Compare VM incarnation and disclose visibility limits. |
| Databricks workspace managed-RG links establish ownership; VM-level `managedBy` can be empty | Use exact owner links, not generated-name guesses or VM-level `managedBy` alone. |
| Historical AKS VMSS may match a current cluster node RG but no current pool name | Backing-model count is not logical-pool count; unmatched pools do not become current planning rows. |
| Flexible VM billing can omit its parent, even when current membership is visible | Direct per-VM billing supports member rows, not historical parent reconstruction. |
| Distinct billed identities include sequential replacements and pricing fragments | Neither billing-row count nor daily distinct identities measures peak concurrency. |

No customer names, scope identifiers, raw evidence, local paths or
customer-derived population/timing statistics are retained here.

Useful billing markers are retained below as interpretation evidence, not
automatic live-resource classification or additional runtime charge filters:

| Resource/source | Fields or markers |
| --- | --- |
| VMSS compute | `AdditionalInfo.VMName`, `VMSSName`, `ServiceType`, `VCPUs`, `UsageType = ComputeHR` |
| AKS backing VMSS | `VMProperties = Microsoft.AKS.Compute.AKS.Linux.Billing`; `aks-managed-poolName` tag |
| Databricks | `Vendor = Databricks`, `databricks-instance-name`, cluster/instance-pool tags; VMName/VMProperties can be null |
| AVD | `EmittingService = WVD`; valid `cm-resource-parent` host-pool tag as additional evidence |
| Batch | Account/pool names, VMName, node type and SKU |
| Machine Learning | Worker/pool identity; `ClusterType` and `EmittingService` distinguish clusters, compute instances and managed inference |
| Managed DevOps Pools | `Microsoft.DevOpsInfrastructure/pools`; `EmittingService = CloudTest`; VM/VMSS names |
| Data Explorer | `Microsoft.Kusto/clusters`; `EmittingService = Azure Data Explorer`; VM/VMSS names |
| ODCR supply | CRG/CR ARM ID; `UsageType = ComputeCR`, not running VM demand |
| Unused financial reservation | `ChargeType = UnusedReservation`; reservation ID or no resource ID |

Explicit historical cluster tags are stronger than inferred VM names; cluster
membership and instance-pool membership are not interchangeable. The projection
retains Tags/AdditionalInfo so runtime can apply the eventual rules without
persisting speculative owner assignments.

## Planned historical report

Slice 3 implements this inventory and historical-consumption contract, not a
pricing simulator. The heading is retained for existing document links.

### Population, ownership and authorization

Current authorized inventory defines the population:

| Workload | Canonical planning unit |
| --- | --- |
| Standalone VM | Normalized VM ARM ID |
| Flexible VMSS instance | Normalized VM ARM ID, retaining current parent |
| Standalone Uniform VMSS | Scale-set ID |
| Standard VMSS-backed AKS node pool | `{clusterId}/agentPools/{poolName}`, linked to backing models |

Reuse [Coverage identities and prerequisites](odcr-coverage-resource-types.md).
Flexible membership changes display type, not identity. Suppress AKS backing
VMSS/member rows to prevent double counting; retain zero-scale current pools.
Otherwise in-scope resources with Failed/Unknown prerequisites remain visible
and contribute matched historical hours/cost. Visibility is not proof of
reservation eligibility. Spot remains in the historical report but not later
ODCR demand.

Apply the live AVD and Databricks exclusions defined below, with a scope notice for
unsupported managed compute, including Batch, Machine Learning, Managed DevOps
Pools and Data Explorer. AVD exclusion is a product boundary around maintaining
CRG associations, not a claim that Azure technically prohibits ODCR for AVD.
An unfamiliar service materializing ordinary Compute resources may remain listed:
the selected queries are not an exhaustive managed-owner classifier. Do not
exclude all managed resource groups; AKS has a supported integration.

The required live query families use paginated REST ARG with explicit
discovered subscription batches of at most 500:

1. `Resources`: VMs and explicitly Uniform VMSS, including configuration,
   size/zones, ownership tags, VM `properties.vmId` and
   `properties.virtualMachineScaleSet.id`. Show Flexible members, not parents.
2. `Resources`: AKS clusters, `properties.nodeResourceGroup` and standard
   `VirtualMachineScaleSets` agent pools. Match backing VMSS by exact
   subscription/node RG/`aks-managed-poolName`.
3. `DesktopVirtualizationResources`: AVD session-host `properties.resourceId`
   and `properties.virtualMachineId`; compare VM incarnation GUIDs.
4. `Resources`: Databricks workspace `properties.managedResourceGroupId` for
   exact managed-RG exclusion. RG `managedBy` is diagnostic corroboration.

Reuse Coverage's actual scope/authorization mechanism server-side, including
scope changes. Establish authorized current inventory before joining history.
Historical child detail follows the authorized current parent's boundary;
avoid unnecessary former-name disclosure. Backend billing access and
subscription membership alone do not authorize disclosure of costs/identities.
The internal loader is not this authorization boundary.

Match history to existing VMs by normalized ARM ID. For current standalone
Uniform VMSS, the only matching rule is equality between the normalized billing
`ResourceId` and the authorized scale set's ARM ID. Do not derive a parent ID
from a billed child-instance ID or use `AdditionalInfo.VMSSName`, generated
instance names or current membership as matching fallbacks.

For AKS, derive subscription and node resource group from the billed resource
identity and require explicit historical pool-name evidence, such as the billing
`aks-managed-poolName` tag. The subscription/node-RG/pool-name combination must
match exactly one current authorized pool; cluster-name tags are optional
corroboration. Include replaced backing scale sets when this match holds,
without requiring them to remain in the current backing-model inventory.
Missing or conflicting ownership evidence is not guessed from generated names
or current membership.
Accept name reuse only as disclosed logical continuity, not proven incarnation.
Reject ambiguous mappings and omit unmatched historical targets. ARM-ID reuse
and current membership do not prove historical incarnation/ownership.
Retain logical-continuity and known ownership caveats in report details,
separately from source coverage and hours-conversion quality. Where returned
evidence identifies an affected current resource, disclose the caveat without
presenting the association as proven. For explicit historical pool names absent
from the current pool list, list the names alphabetically and their net
compute-hours over the report's shared period on all current pools sharing the
exact subscription/node resource group. State that their records are excluded
and that the notice is shared. Reuse normal unit conversion, signed stable sums
and coverage quality; label hours partial or unavailable as appropriate. Display
two decimal places, retaining the sign and a less-than-0.01 indication for
nonzero subprecision totals. Missing, conflicting or ambiguous evidence retains
a separate ownership warning rather than being described as a history-only name.
Accepted replaced backing-model history alone does not trigger either warning.
There is no deleted-resource toggle or initial per-instance drilldown.

### Coverage window and partial data

Use one shared rolling 30-calendar-day target window. Its end is the earlier of:

- the newest committed coverage date across participating sources; and
- UTC today minus the consumer's configured billing lag.

Start is end minus 29 days, inclusive. An older source does not move the shared
window backward. Participating sources are enabled sources plus sources with
retained billing data, not merely discovered sources. Disabled sources
participate until their retained data is flushed or expires; enabled sources
without snapshots still participate.

Use the projection's served source settings and committed input coverage, reading
across monthly snapshots. Acquisition requests through today and applies no
billing lag. A running/failed refresh does not advance coverage or invalidate
previously committed dates. Calendar finalization is not invoice closure.

A date is complete only when all participating sources cover it, independently
of resources. Within complete coverage, absent matching resource/day records
mean zero; do not reconstruct whether a VM existed or was deallocated.
For incomplete dates, show available observations as Partial, or Unavailable
when none exist, never an unqualified zero.

Period totals include available observations and a partial-coverage warning.
Expose actual covered dates/gaps and freshness; shorter history is not a
complete 30-day observation. A source without a snapshot has unavailable history;
if none has a snapshot, no historical window can be populated. Keep inventory
visible regardless.

Acquisition publishes successful sources independently; projection publishes one
complete derived generation. Combine legitimate resource/day records across
sources and retain provenance. A resource can move between billing sources:
do not assign it permanently to one or infer source membership from missing rows.
No per-resource completeness model or historical billing-source membership
collector is required. Completeness is relative to configured/retained sources,
not proof that no charges exist in an unconfigured former account.

### Consumer read and serving boundary

The report service consumes only `CostDetailsProjectionLoader.open`, immutable
`ProjectionMetadata`/`ProjectionSnapshot` and `ProjectionBatch`. It does not
import projection stores or interpret physical manifests, paths, shards,
storage clients or leases. Actual server-side inventory authorization precedes
the historical join; internal loader access is never authorization.

Discover the window through a metadata-only open at the billing-lag cutoff,
without consuming batches, then reopen the calculated inclusive range. Verify
that the served generation still matches the metadata used to calculate the
window. Allow at most three metadata/window attempts on generation changes;
continued churn fails explicitly. Do not mix generations after consumption has
started. Absent projection data or an available generation without snapshots
leaves history unavailable and inventory visible; read failures are errors,
not unavailable-history success responses.

Stream one bounded batch at a time and match each record to at most one
authorized canonical resource. Retain aggregate state, not the complete billing
population or raw Tags/AdditionalInfo. State is keyed by authorized resource,
the 30-day window, currency and the fixed pricing buckets. Distinct-instance
counting has additional identity cardinality that must be included in memory
measurements; bounded Arrow batches alone do not prove bounded report memory.
Deduplication for distinct counts must not deduplicate hours or monetary records.

Use one report response for the list and its resource drawers, following
Coverage's loaded-response pattern. Return compact daily aggregates and period
mix, not per-instance billing rows or raw ownership metadata. Reuse those
aggregates on drawer opening; do not rescan projection files per resource.
Represent complete zero days, partial observations and unavailable days through
explicit backend states or shared backend-defined daily defaults. Expanding a
selected drawer must not independently infer coverage or recalculate domain
assessments in the browser.

The adapter is `POST /api/odcr/plan`, with the existing Global Filters
request shape and User-policy/ODCR-feature guards. Its schema-version-1 envelope
is `{count, metadata, value, details}`. `value` contains canonical inventory
rows and period measures; `details` is keyed by the same authorized canonical
IDs and contains configuration context, daily observations and period pricing
mix. Metadata supplies the served generation, window, coverage/freshness,
prerequisite definitions, request dimensions and scoped exclusion counts.
Coverage and hours-conversion quality remain distinguishable. Numeric zero,
Partial and Unavailable must be explicit, not inferred from missing fields.
Do not expose billing scopes, raw billing identities, excluded-resource details
or storage metadata.

Implementation owners are [inventory](../../services/odcr_plan_inventory.py),
[aggregation](../../services/odcr_plan.py) and the
[HTTP adapter](../../functions/odcr_plan_bp.py). The adapter uses Coverage's
Global Filter parser, caller identity, App Scope and request-dimension view.
Discovery uses five caller-token ARG families (VM, Uniform VMSS, AKS pool,
AVD registration and Databricks workspace), without reservations, instance
inventory or coverage-decision retrieval.

The schema-1 response uses these explicit measure fields:

| Location | Contract |
| --- | --- |
| `metadata` | `generation`, `projectionState` (`unavailable`, `empty`, `available`), `publishedAt`, nullable 30-day `window`, `coverage`, scoped `exclusions`, prerequisite definitions and request dimensions |
| `coverage` | Overall `state`, per-date source counts/states, `completeDates`, `partialDates`, `unavailableDates`, participant count and oldest known source publication |
| `value[].period` | `hours: {value, state, reasons}`, `costs: [{currency, amount}]`, `coverageState`, `observationCount` |
| `details[id]` | Safe current `configuration`, logical-continuity/ownership `caveats`, `daily`, `pricingMix`, nullable `percentageReason` |
| `daily[]` | Date, the period measure shape, and `distinctInstances: {value, state, reason}` |
| `pricingMix[]` | One entry per fixed bucket with hours quality, currency-separated costs and nullable percentage |

Hours states are `complete`, `partial` or `unavailable`. Source coverage remains
separately explicit even when conversion is calculable. Unavailable hours and
distinct counts have null values, never fabricated zeros. A complete zero-match
day has zero hours and an empty cost-currency list (no currency is invented).
An available generation without snapshots has no window; committed zero-match
snapshots can still establish complete coverage. A conflicting current pool
node resource group cannot authorize a historical join; conflicting current VM
incarnations cannot establish an AVD exclusion.

An empty authorized population still reads generation/coverage metadata but
does not consume historical batches.

### Runtime interpretation and calculations

Runtime, not the builder, owns:

- Authorized inventory, ownership/canonical identities and history matching.
- Quantity/unit conversion, pricing-model/term normalization, daily/period
  totals and pricing mix.

Within the selected period, include projected VM-category records that match
authorized current resources under the matching rules above. Do not add charge
allowlists or exclusions based on `PricingModel`, `ChargeType` or
`AdditionalInfo.UsageType`, and do not require a `ComputeHR` marker. Missing,
unfamiliar and future values remain included when the resource matches.
Preserve fragments, refunds, signed corrections, zero-cost records and
duplicates. Records without an authorized resource match do not contribute;
there is no separate runtime charge-classification layer.

Port the established `az-toolbox` `core.units_of_measure` helper into this
repository using its conventions rather than designing a new parser. Preserve
its recognized tokens, numeric factors and suffixes, numerator/denominator
parsing, dimensional compatibility and conversion semantics. Retain the reusable
`get_quantity(source_unit_of_measure, quantity, target_unit_of_measure)` contract;
the report's target is `1 Hour`. Unknown tokens and incompatible dimensions
remain explicit conversion failures. The reusable port is
[core/units_of_measure.py](../../core/units_of_measure.py).

Unit conversion is not automatic RI normalization or proof of charge semantics.
Keep the helper independent of ODCR ownership, aggregation and presentation so
other consumers can reuse it. Reusing the helper does not introduce pricing
simulation into this report.

Missing quantities or units that cannot be converted do not invalidate otherwise
usable matched compute costs. Sum the calculable hours and mark affected daily
and period hours Partial when some contributions cannot be calculated. If no
contribution can be calculated and unresolved contributions remain, hours are
Unavailable, not zero. A valid zero quantity remains calculable evidence.
This measure-level uncertainty is separate from committed source coverage.

Represent this condition with a discreet warning icon beside the affected hours
value, not a page-wide warning. The tooltip explains whether hours are partial
or unavailable and why, such as a missing quantity or unsupported unit. Make the
same explanation available on keyboard focus. Unavailable hours use the shared
unavailable-value presentation rather than a numeric zero.

Historical amortized cost is the sum of `CostInBillingCurrency` on all matched
projection records in the selected period, including signed corrections. Keep
separate currency totals; no implicit exchange conversion or ActualCost
relabeling.

Use one **Historical amortized cost** column in the main table, with a separate
line per currency within each cell. Single-currency values occupy one line.
Identify each currency unambiguously and preserve signed amounts; do not create
dynamic per-currency columns or a combined cross-currency total. Use the same
one-cell, separate-line presentation for costs in the drawer's daily observations
and period pricing-mix tables.

The period pricing mix has PAYG, RI 1y/3y, SP 1y/3y, Spot and Unknown buckets,
with signed hour totals, observed-hours percentage and amortized cost by currency.
`PricingModel` is not an inclusion filter: retain records regardless of its
value, including missing, unrecognized and future values. Classify missing or
unrecognized pricing models as Unknown rather than excluding their records.
Normalize terms including `12`/`36`, `1Year`/`3Years` and `P1Y`/`P3Y`.
Compare model and term tokens case-insensitively after trimming whitespace.
`OnDemand` maps to PAYG, `Reservation` to RI for a recognized term, `SavingsPlan`
to SP for a recognized term, and `Spot` to Spot. Other model values and
unrecognized RI/SP terms map to Unknown, without discarding hours or cost.
Unknown model/term stays explicit and within the hours denominator, not PAYG.
Spot history uses source pricing evidence, not current priority. A zero-hours
period has no observed percentage mix; inconsistent/signed quantities must
not create fabricated percentages. Benefit/reservation identity is not required
for this historical mix.

Calculate pricing percentages only when total observed hours are positive and
every bucket's net hours are nonnegative. Otherwise withhold percentages for all
buckets, retaining signed hours and costs, with a discreet explanatory tooltip.
Do not clamp negative buckets or take absolute values to manufacture a mix.
Negative correction records do not themselves invalidate percentages when the
resulting bucket totals satisfy these conditions.

### Table, drawer and performance

#### Page placement and structure

The report appears as **ODCR Plan**, between **ODCR Coverage** and **ODCR Usage**
under On-Demand Capacity Reservations.

The page is read-only and table-first, in this order:

1. A Refresh action.
2. A compact observation-period, freshness and coverage notice.
3. Search, local resource filters and Reset resource filters, using the existing
   Coverage control presentation.
4. The resource table and pagination, with load duration and relative load age
   in the footer, matching Coverage and Usage. Failed or invalidated loads do
   not retain a successful-load summary.

Selecting a resource opens its detail drawer. The page reuses the application's
Global Filters for Subscription, Location and Business Context.

Local filters reuse Coverage's controls for Subscription, enabled Business
Context fields, Resource group, Region, Deployment, Size, Resource type and
Prerequisite status, alongside search and Reset resource filters. They narrow
the loaded population within the applied Global Filters without another history
request. Values within a filter are ORed and separate filters are ANDed before
pagination. No Coverage decision/priority, CRG, capacity-backing or
historical-metric filters are included in Slice 3.

Refresh reloads the report; it never starts acquisition or projection. Coverage
decisions remain edited in ODCR Coverage. No summary-chart dashboard, scenario
controls or capacity recommendations are part of this page.

Below the table and pagination, show a compact exclusion notice:
**Not included in the table above: <count> AVD VMs · <count> Databricks resources.**
An expandable **Why excluded?** explanation states that AVD is outside the
supported workflow for maintaining capacity-reservation associations, not
technically prohibited from using ODCR, and Databricks workspace-managed compute
is outside the supported planning workflow.

Counts describe caller-visible resources identified for exclusion within the
applied global scope, before local table filters and search. Local filtering
does not change these counts. Do not fetch or expose excluded-resource details
solely to support local filtering of the notice; counts are not estate-wide
totals.

#### Resource identity columns

Use the same identity presentation and column order as ODCR Coverage: Name,
Subscription, enabled Business Context fields, Resource group, Region,
Deployment and Size. Name includes the resource-type icon and uses cluster /
pool identity for AKS; a pool's resource group is the cluster resource group.
Reuse Coverage's portal links, copy actions, full-name tooltips and logical /
physical zone presentation. Deployment and Size describe current configuration,
not historical placement or size. Only Name is frozen horizontally; Subscription
scrolls normally. The name menu contains copy actions, not a duplicate drawer
action. Deployment uses the shared inline Log/Phy switch and explanation.

For Slice 3, follow the identity columns with Prerequisite status, Period
compute-hours and Historical amortized cost. Do not include an ODCR Coverage
decision/priority column or decision-editing controls.
Numeric headers and values are right-aligned on the main table and both drawer
tables. Empty cost observations display a dash; unavailable source coverage
remains explicitly unavailable.

| Surface | Required content |
| --- | --- |
| Main table | Resource name/type, current size, prerequisites, shared subscription/region context, period compute-hours, historical amortized cost by currency and coverage warning |
| Resource drawer | Coverage-style resource header with resource group, subscription and location; configuration/parent details, date-by-date source coverage in the daily hours/cost table and compact period pricing-mix table |
| Uniform VMSS/AKS daily detail | Instance-hours and distinct billed instances where identity evidence is reliable; unavailable otherwise, not zero or billing-row count |

The drawer omits prerequisite details, the duplicate covered-dates/gaps
expansion and generic continuity/concurrency paragraphs. The API retains its
logical-continuity caveats; actionable ownership warnings and hours-quality
explanations remain visible. Individual VMs, including Flexible VMSS members,
omit the distinct-billed-instances column because it is not applicable.

There are no average-hours metrics, weekday/weekend averages, daily pricing
splits, per-instance chart series or concurrency claims in this report.
Aggregate instance-hours may exceed 24 per day and are not per-VM uptime.
Do not clamp them or introduce active-day-only denominators.

Sum unrounded values using stable bounded sums and explicit reconciliation
tolerances. Retain compensation when combining bounded accumulators; do not
reconcile from rounded or formatted values or retain every billing row solely
for summation. Daily hours and period pricing-bucket hours reconcile with the
resource's period hours over the same calculable contributions. Daily and
pricing-bucket costs reconcile with period cost independently for each currency,
including records whose hours cannot be calculated.

For float64 reconciliation, totals `a` and `b` agree when
`abs(a - b) <= max(1e-9, 1e-12 * max(abs(a), abs(b)))`, in hours or the individual
billing currency's units. These are comparison tolerances only: never round,
clip, replace a residual with zero or change percentage eligibility using them.
Zero/nonzero and sign-preservation checks remain separate requirements. A
non-finite aggregate or reconciliation failure is an explicit report error, not
a clamped result or successful empty report.

Display hours to two decimals, currency through the shared formatter, distinct
counts as integers and pricing shares to one decimal. Preserve exact zero versus
signed amounts below display precision, such as `<0.01`; rounding must not
silently turn tiny residuals into zero. Rounded shares need not total exactly
100%.

Compute list totals in one bounded pass over the selected period, not
per-resource downloads, and avoid needlessly repeating the scan for a drawer.
No persisted summaries, speculative indexes or extra serving stores are required.
For Slice 3, use soft response-time targets of p95 <=15 seconds for a cold report
load/refresh through a usable main table and p95 <=1 second for opening a resource
drawer with daily observations and period pricing mix. Report-load timing
includes inventory, projection reading, aggregation, response serialization and
browser preparation, not just projection loading.

Measure cold-load bytes, requests, peak memory and end-to-end latency on a large
synthetic all-access population, recording sample counts and measurement
conditions. Record deviations from the soft targets; exceeding them is not by
itself a Slice 3 acceptance failure. Correctness and bounded processing remain
required. Performance refinement is a larger focus for the following slice as
the Plan module's full feature set is finalized. The builder benchmark does not
validate this report path, and Azure-hosted validation remains deferred.

## Slice 3 implementation sequence

This sequence records the implementation dependency order. The validation
record below distinguishes executed checks from remaining verification.
The acquisition/projection boundary and existing Coverage/Usage behavior remain
unchanged.

| Step | Work and completion boundary | Prerequisites |
| --- | --- | --- |
| 1. Authorized planning inventory | Reuse caller-token ARG, App Scope, request dimensions, canonical ownership and prerequisite evaluation. Add the specified AVD/Databricks discovery and scoped exclusion counts. Keep native evidence internal, reconcile ownership before filters and omit unrelated capacity-backing/decision retrieval. Complete when synthetic inventory and authorization cases establish the exact planning population. | None |
| 2. Reusable unit conversion | Port the established unit helper and preserve its parsing/conversion contract. Verify compatible factors/dimensions, signed quantities and explicit failures without replacing it with a new parser. Do not add pricing simulation. | None; independent of step 1 |
| 3. Historical report service | Use steps 1/2 and the public loader to calculate the shared window and committed coverage, perform the agreed matches in one batch pass, and produce daily/period hours, currency-separated costs, reliable distinct counts and period pricing mix. Preserve typed provenance and explicit quality states; enforce arithmetic reconciliation. | Steps 1 and 2 |
| 4. User-scoped HTTP contract | Add the planned adapter, existing guards/error conventions, Global Filters request validation and versioned envelope. Validate that every row/detail is authorized and all list/drawer measures describe one served generation. Report retrieval failures explicitly without starting collection or returning empty success. | Step 3 |
| 5. Read-only Plan page | Add ODCR Plan between Coverage and Usage using the agreed controls, columns, notice, exclusion footer and resource drawer. Reuse shared table/resource actions, request cancellation, stale-response rejection, loading states and accessible drawer lifecycle. Drawers use the loaded report response, not another history scan. | Step 4 |
| 6. Contract and regression verification | Add focused owning-layer tests and synthetic integration/browser cases for the acceptance checklist below, including loader-boundary tests and preserved Coverage/Usage behavior. No customer data or live billing refresh is required. | Steps 3, 4 and 5 |
| 7. End-to-end measurement and validation record | Exercise the report at large synthetic all-access scale, record latency/bytes/requests/memory and soft-target deviations, then record only actually executed results and remaining gaps. Hosted validation remains deferred. | Steps 5 and 6 |

### Acceptance checklist

Checked items have local automated or synthetic browser evidence, not hosted
certification. Measurement-specific evidence and limitations are recorded below.

#### Authorization and population

- [x] User/Admin policy and ODCR feature activation are enforced before protected
  work; denied requests perform no historical read.
- [x] Caller-token resource visibility, App Scope and Global Filters determine
  the population. Subscription visibility or backend billing access alone cannot
  expose resource history, details or identifiers.
- [x] VMs, individual Flexible members, standalone Uniform VMSS and supported
  AKS pools have the agreed canonical identities. Zero-scale and Failed/Unknown
  prerequisite resources remain visible; AKS backing rows are not duplicated.
- [x] AVD exclusion compares VM incarnation evidence; Databricks exclusion uses
  exact workspace managed-RG links, not generated names or a blanket managed-RG
  exclusion. Counts are scoped before local filters and expose no excluded rows.
- [x] Uniform VMSS matching is exact normalized billing ResourceId equality
  only. Child-ID derivation, VMSSName and current-membership fallbacks are absent.
- [x] AKS matching requires a unique exact subscription/node-RG/historical
  pool-name match, accepts replaced backing models when proven, and rejects
  missing/conflicting ownership. No historical-only resources are introduced.
- [x] Shared AKS notices list unmatched historical pool names and observed-period
  compute-hours, with separate missing/conflicting evidence warnings. Synthetic
  report tests cover group/subscription isolation, sorted names, cross-day/unit
  aggregation, retained duplicates/corrections and partial/unavailable hours.

#### Projection, coverage and arithmetic

- [x] Report consumers use only the public typed loader boundary. A metadata
  probe consumes no batches, and window reads verify generation consistency.
  Repeated publication changes, busy/lost protection and read errors are explicit.
- [x] Unavailable projection, an available empty generation and committed
  zero-match snapshots remain distinct. Coverage uses committed snapshot
  intervals and captured participation, not returned row dates or newer settings.
- [x] The shared window spans 30 inclusive UTC calendar dates with the existing
  billing-lag setting. Older sources do not move it backward; missing enabled
  sources, retained disabled sources and cross-month gaps affect completeness.
- [x] Complete missing resource/day observations become zero; incomplete
  observations remain Partial/Unavailable. No creation-aware, lifecycle or
  historical source-membership inference is added.
- [x] All matched records contribute without PricingModel, ChargeType or
  UsageType filters. Refunds, negative/zero values and duplicate fragments remain
  intact; unmatched records never contribute.
- [x] The reused unit helper converts to `1 Hour`. Missing quantities and
  unsupported/incompatible units affect hours only, preserving usable costs and
  the discreet hover/focus explanation; they never become fabricated zero hours.
- [x] Daily, period and pricing-bucket sums reconcile using the specified
  tolerances, independently per currency. Verify cancellation, mixed magnitudes
  and tiny signed residuals against a stable independent reference such as
  `math.fsum`; zero/sign preservation is not tested merely with a tolerance.
- [x] Every matched record contributes to exactly one pricing bucket. Unknown
  models/terms remain in Unknown; supported term aliases normalize consistently.
  Percentages are withheld for nonpositive total hours or any negative net
  bucket, without changing signed hours or costs.
- [x] Distinct billed-instance counts use reliable explicit identity evidence,
  deduplicated across pricing fragments within a day. Missing/conflicting
  identity evidence gives Unavailable, not row counts, model counts or zero.
  Reused names/IDs are not presented as proven incarnations or concurrency.

#### Serving and frontend

- [x] The response contains only authorized canonical rows/details and sanitized
  report metadata; source billing scopes, physical storage details and raw
  billing evidence remain internal.
- [x] One bounded history pass produces reusable list/drawer aggregates.
  Processing retains bounded batches and aggregation/identity state, not all raw
  billing rows. No per-resource downloads, persistent summaries or new indexes
  are introduced.
- [x] ODCR Plan uses the agreed page structure, local filters, identity columns,
  prerequisite status, period hours and single multi-currency cost column.
  Coverage decisions, editing controls, charts and simulation are absent.
- [x] The drawer shows daily observations and compact period pricing mix using
  the loaded response. Aggregate hours can exceed 24 per day and are not labelled
  uptime. Tiny signed values, unavailable states and per-currency lines render
  consistently across surfaces.
- [x] Global-scope changes/refresh invalidate old report and drawer state;
  cancelled or stale responses cannot repopulate them. Local filters/search do
  not change exclusion counts. Validate loading, empty, error, keyboard/focus
  behavior and narrow-screen layout using synthetic data.

#### Measurement and preserved boundaries

- [x] Use a cold synthetic all-access case at least at the existing projection
  fixture's 1.2-million-row scale, with 1,000 subscriptions and 300,000 billed
  resource identities; separately state the current canonical-resource count,
  distinct-instance cardinality, dates, source counts and payload sizes.
- [x] Include complete, empty/zero-match and partial-coverage correctness cases,
  plus concurrent report reads and a scope-restricted caller. Record failures as
  failures, not empty successes or successful latency samples.
- [x] Measure server stages and browser preparation through a usable main
  table, and drawer opening through usable daily/mix content. Use at least 20
  cold-load and 20 drawer samples for a p95 observation, recording the percentile
  method, sample counts, cache/process conditions, fixture shape and environment.
- [x] Record total bytes/requests, peak memory including aggregation and
  distinct-identity state, and soft-target deviations. The 15-second report and
  1-second drawer targets are not hard Slice 3 acceptance gates.
- [x] Existing pipelines, schedules, manual refresh, operation gates, retained
  data and Usage collectors are unchanged. Report Refresh starts no pipeline.
  No Azure-hosted validation, deployment or managed-identity certification is
  claimed from synthetic/local results.

### Slice 3 local validation

Executed on Windows with the repository virtual environment and Node, using
synthetic fixtures and mocks only:

| Check | Result |
| --- | --- |
| Unit conversion, planning inventory/report/API, actual User/Admin and feature policy, function discovery, frontend contract/model and asset integration | 175 passed; 96 subtests passed |
| Direct comparison with the supplied reference quantity converter | 1,156 parser/conversion cases matched, including failures, signed/zero quantities and compatible dimensions |
| Existing Coverage, canonical inventory, prerequisites, Usage and their HTTP adapters | 291 passed |
| Projection service/adapter and Data Collection facade regressions | 79 passed |
| Frontend and static demo behavioral suites | 70 passed |
| Plan presentation and directly affected frontend integration | 18 focused JavaScript tests; 89 asset/report-model Python tests and 95 subtests passed |
| Pylance checks for the new report service, inventory and adapter | No syntax errors or error diagnostics |
| Combined Python selectors above, rerun in an isolated Python 3.12.10 environment | 545 passed |
| Opt-in large synthetic report correctness integration | 1 passed in 219.20 seconds; restricted, partial, covered zero-match, empty, unavailable, broken-reader and concurrent cases |

Focused cases include unavailable/empty/zero-match generations, a metadata probe
that cannot consume batches, bounded generation-change retries, explicit reader
failures, retained disabled and missing enabled sources, cross-month gaps,
exact VMSS matching, replaced/ambiguous AKS owners, conflicting AVD incarnations,
multiple currencies, missing/unconvertible hours and tiny signed residuals.
Arithmetic checks use independent `math.fsum` expectations across daily and
pricing-bucket accumulator merges, not display-rounded reconciliation.

Synthetic integrated-browser checks exercise the real Alpine page with a
loopback mock API and 25- and 54-resource responses: approved column order, search,
pagination population, fixed exclusion counts/reasons, five-row loading
skeleton, filtered and in-scope empty states, explicit HTTP 502 errors, and
loaded-response drawers without another report request. Daily/mix content,
48 instance-hours in one day, separate EUR/USD lines and negative `<0.01`
amounts render without clamping. Warning explanations are keyboard-focusable.
Drawer Close receives focus, Tab remains contained, Escape closes warnings and
the drawer, opener focus is restored, and nested copy menus consume Escape
before the drawer. No visible charts or decision editor appear. At a 390px
viewport, the document remains 390px wide and tables scroll locally.
The table frame remains 600px high while loading and after loading at both
1440px and 390px viewport widths.

Presentation checks confirm that only Name stays frozen during horizontal
scrolling, the shared Log/Phy switch and hover explanation work, numeric
headers/values align right and the name menu contains only copy actions.
Footer timing appears only after a successful current load, resets on refresh
and stays hidden after an error. Drawer identity is in the header; prerequisite
details and repeated boilerplate are absent while actionable ownership warnings
remain. Standalone and Flexible VMs have four daily columns, Uniform VMSS and
AKS have five, including matching empty-history colspans. Empty cost observations
render as a dash; unavailable coverage remains explicit. These drawer checks
add no report requests and produce no application errors; a deliberate mock
502 tests the failure state.

These are synthetic local behavior checks, not native assistive-technology,
real Azure inventory, billing completeness or hosted performance certification.

### Slice 3 synthetic report measurements

The fixture contains 1,200,000 projected records, 1,000 subscriptions and 300,000
billed resource identities. Its current authorized population is **1,000 AKS
pools**, not 300,000 current resources. Four pricing fragments per identity
produce 300,000 distinct instance identities and 300,000 resource/day/instance
pairs: ten distinct instances per pool/day. The period is 2026-10-16 through
2026-11-14, with three sources, two months and 27 Parquet shards totalling
8,670,037 bytes. This highly compressible fixture is not representative of
arbitrarily large tags, source populations or manifest metadata.

The browser exercised the real Alpine page and a loopback harness that launches
a fresh Python worker through the actual API adapter, report service and public
projection loader for every report request. Only external identity, scope,
reference data, ARG and blob transport are synthetic. No real acquisition,
projection refresh, Azure resources or customer data were used.

Conditions: shared Windows 10 build 26300 host, eight logical CPUs; Python
3.12.10, PyArrow 26.0.1; integrated Chromium 150/Electron 43 browser at 1440x1000.
Browser assets are warm, report state is invalidated before each sample, workers
are fresh and the OS file cache is not flushed. Some initial attempts overlap
the separate synthetic concurrent-reader correctness exercise. Report timing
includes worker startup, test-only response-file handoff and correctness
validation, HTTP transfer, client preparation and two animation frames. It
requires 20 visible usable table rows from the 1,000-resource response. API
timing excludes worker startup and test-only validation. Drawer timing uses 20
different loaded rows, DOM row activation and two animation frames, requiring
30 daily rows, seven pricing rows and Close focus; closing restores opener
focus. Neither drawer opening nor pagination starts another history scan.

Percentiles use nearest rank, `ceil(0.95 * n)`: rank 19 of 20 successful samples.
Stage percentiles are independent and must not be added together.

| Measurement | Samples | Observed range | p95 |
| --- | --- | --- | --- |
| Report request through usable main table | 20 successful of 28 attempts | 41.331-71.722 s | **66.571 s; misses the 15 s soft target** |
| API adapter through serialized response | Same 20 successful reports | 37.149-67.891 s | 59.166 s |
| Server scope | Same 20 | 0.2-1.1 ms | 0.7 ms |
| Server inventory | Same 20 | 174.8-452.7 ms | 328.8 ms |
| Server history | Same 20 | 36.751-67.518 s | 58.651 s |
| Server JSON serialization | Same 20 | 154.3-349.2 ms | 274.9 ms |
| Browser preparation after response end through paint | Same 20 | 329.7-580.5 ms | 493.2 ms |
| Loaded-response resource drawer | 20 successful | 49.4-151.3 ms | **112.0 ms; meets the 1 s soft target locally** |

Per successful report:

- One actual loopback report POST transfers 16,770,404 response-body bytes
  (16,770,704 browser-reported transfer bytes); no compression is applied.
- Projection transport accounts for 8,684,963 downloaded bytes in 37 downloads,
  within 72-74 operations including metadata, properties and generation
  pin/renew/release. These are isolated fixture operations, not Azure requests.
- ARG accounts for five mocked logical query-family calls and 679,896 response
  bytes, not real Azure pagination or network latency. Identity, scope and
  reference values are in process with no modeled transport.
- Combined accounted response bodies total 26,135,263 bytes. The one browser
  POST, five logical ARG calls and 72-74 projection operations total 78-80
  mixed-layer operations, not 78-80 real network requests. Warm bootstrap
  assets, unmodeled upstream headers and helper-file IO are excluded.
- Worker OS peak working set is 375.98-390.34 MiB, including imports,
  aggregation, retained distinct-identity state and response serialization,
  measured before test-only JSON validation. Browser post-paint JS heap is
  approximately 49.09-76.18 MiB; this is not browser process peak memory.
  Loopback-helper and whole-machine peak memory were not instrumented.
- All 20 drawer opens add **zero report requests and zero backend workers**.

The following are original Slice 3 results, before the Slice 4 reader change.
Failures remain failures, excluded from successful latency samples: six report
attempts encounter the synthetic exclusive-reader lease and return backend
502 errors; a harness error initially converts those into empty HTTP responses
instead of forwarding the error and is corrected. Two further attempts fail
with browser `ERR_NETWORK_IO_SUSPENDED`. The UI surfaces request errors rather
than empty successes. One preliminary drawer probe uses an incorrect ARIA
selector and is excluded; the corrected probe supplies the 20 samples above.
These results do not establish production availability or multi-worker behavior.

The original large correctness integration separately verifies a one-resource caller
(1,200 matched records), partial coverage (1,200,000 matches), covered zero-match
data, a committed empty generation and unavailable data. A broken snapshot
returns an explicit 502. Two simultaneous synthetic readers produce one complete
200 response and one explicit busy 502, not two successful timing samples.
Slice 4 supersedes that concurrency result with two complete successful reads,
recorded below; it does not replace these original latency measurements.
The benchmark is opt-in:
`$env:ODCR_PLAN_BENCHMARK="1"; python -m pytest -q -s tests\integration\test_odcr_plan_benchmark.py`.
Set `ODCR_PLAN_BENCHMARK_CORRECTNESS_ONLY=1` to omit the repeated timing samples.
Results go to the ignored `artifacts\odcr-plan-benchmark` directory unless
`ODCR_PLAN_BENCHMARK_RESULTS` selects another one. The correctness cases include
an `unmatched` scenario where all 1.2 million rows miss 1,000 current pools.

Separate preparatory backend-only evidence contains 14 successful API samples
at 46.5-124.2 seconds using Python 3.11.9/PyArrow 22.0.0. It is not an n=20
percentile and is not mixed into the browser results. History processing
dominates the measured report cost; the missed soft target is a performance
refinement lead, not a hard Slice 3 acceptance failure. Real Blob/network
latency, Azure worker limits, native assistive technology and Azure-hosted
validation remain deferred.

## Intermediate Slice 4: projection concurrent reads

Implemented and locally validated. This is a focused infrastructure
interlude after local Slice 3, not a change to Slice 3 report calculations,
authorization, matching or UI, and not an advance of deferred sizing/pricing.

### Scope and lifecycle

- Remove exclusive reader leases from the projection loader so independent
  reports can read the same immutable generation concurrently. Keep public
  loader interfaces, bounded streaming, provenance/accounting validation,
  unavailable/empty distinctions and generation consistency.
- Record a generation's retirement timestamp when publication replaces it.
  Existing refresh cleanup may reclaim it only after a fixed internal 24-hour
  grace period, while preserving contributions needed by current or retained
  generations. Grace is measured from retirement, not file creation.
- Keep cleanup inside existing refresh/flush orchestration and writer/shared
  gates. No dispatcher operation, daily task, schedule/configuration change,
  new Settings table, reader registry or concurrent-build protocol.
- If refresh never runs again, obsolete files may remain until a subsequent
  refresh or explicit flush. This is an accepted storage-reclamation trade-off,
  not a reason to block report reads or add independent maintenance.
- Intentional admin projection flush immediately unpublishes and starts bounded,
  resumable physical deletion of projection output, bypassing normal retirement
  grace. It does not wait for readers or alter acquisition data.
- Reads interrupted by flush or exceptionally late normal reclamation may fail
  through the ordinary error path. Never return silently incomplete aggregates,
  mix generations or replay a partially consumed stream. No automatic
  whole-report restart, GC-specific message or new reader deadline protocol.
- Acquisition's evidence reader, exclusive pins, source configuration, retention
  policy and lifecycle remain unchanged. The existing shared `cost_details`
  gate continues to serialize acquisition and projection writer operations.
  Avoid changing the acquisition reader indirectly through shared store helpers.

### Implementation and verification

The loader no longer depends on acquisition's `ReaderLease` or `pin_snapshot`.
It still validates context lifetime during bounded spooling and Arrow iteration.
The store deletes eligible retired entry points idempotently without acquiring
a reader lease. Cleanup considers any eligible queue entry, protects younger
retired generations from staging expiry, and checkpoints bounded deletion.

Retirement uses the actual pointer-publication attempt time, not an earlier
create-only manifest timestamp reused after a failed publication. Legacy
retirement entries lacking `retiredAt` fail normal cleanup explicitly with
projection flush/rebuild guidance rather than guessing an unsafe age. Explicit
flush bypasses this check. No local or customer dataset was reset or recollected
as part of implementation; acquisition/settings need no migration.

Local validation, 2026-12-23 UTC:

| Check | Result |
| --- | --- |
| Projection/acquisition/store/HTTP/Data Collection regressions | 189 passed, 1 deselected; the initial run had the unrelated date assertion described below |
| Plan inventory/service/User API and frontend integration | 158 passed, 95 subtests passed |
| Scheduler registry/cadence/dispatcher, settings and scheduler persistence | 161 passed, 37 subtests passed |
| Plan JavaScript suite | 18 passed |
| Isolated real Blob lifecycle | 1 passed in 7.23 s; two independent SDK clients, publication during overlapping reads, just-before/at 24-hour boundary, expired-read failure and disruptive projection-only flush |
| Large synthetic report correctness/concurrency | 1 passed in 137.97 s; both independent report processes must return complete HTTP 200 responses; busy 502 is no longer accepted |
| Python editor validation | Pylance syntax checks passed for all six changed Python files; no production-file error diagnostics; changed internal constructor call site is compatible |

Focused lifecycle cases also verify immutable old manifests, shared contribution
references across retained generations, old file timestamps, eligible entries
behind younger queue entries, publication/deletion retries, missing current
manifests, pre-consumption pointer rereads, no replay after interruption, explicit
legacy-state failure, closed reads and independent reader failure. Existing
stale-writer/delayed-flush fencing and acquisition lease/cache tests still pass.

The deselected acquisition case
`test_plan_uses_enabled_billing_sources_without_app_scope_or_lag` compares the
UTC-derived collection end with `date.today()`. During this run local date was
2026-12-24 and UTC date was 2026-12-23, producing the unrelated one-day mismatch.
Neither acquisition code nor that test was changed. The successful 189-test
rerun explicitly excluded it; this is not an all-green full-suite claim.

The large fixture is unchanged: 1,200,000 projected records, 1,000 current pools,
300,000 billed identities and resource/day/instance pairs, three sources,
30 days and 27 Parquet files. Socket connections are prohibited in the
file-backed report workers. Both fresh processes reach a shared start barrier;
strict exclusive filesystem leases remain implemented in the transport double,
so reintroducing reader pins would fail this check. Separately, the Blob test
uses only a fresh synthetic container in an owned loopback emulator; that
container and emulator data were removed and the helper stopped.

| Concurrent complete report measurement | Worker 1 | Worker 2 |
| --- | --- | --- |
| HTTP status / matched records | 200 / 1,200,000 | 200 / 1,200,000 |
| Current resources / resource-day-instance pairs | 1,000 / 300,000 | 1,000 / 300,000 |
| API through serialized response | 44.781 s | 44.905 s |
| History stage | 44.372 s | 44.492 s |
| Peak process working set | 380.18 MiB | 380.53 MiB |
| Response-body bytes | 16,770,404 | 16,770,404 |
| Projection operations / downloads / downloaded bytes | 64 / 37 / 8,684,963 | 64 / 37 / 8,684,963 |

Each worker also makes five mocked logical ARG calls accounting for 679,896
response bytes; other synthetic identity/scope/reference values have no modeled
transport. This is local backend-only evidence with Python 3.12.10/PyArrow 26.0.1,
fresh interpreters, no application warmup and unflushed OS file caches, not real
Azure request counts or latency. Some small regression suites ran while this
correctness exercise was active. The restricted caller still returns one
resource/1,200 matched records, partial coverage preserves 1,200,000 matches,
zero-match/empty/unavailable remain distinct, and a broken snapshot returns
explicit 502.

This run uses `ODCR_PLAN_BENCHMARK_CORRECTNESS_ONLY=1`: two concurrent successful
measurements, not a new n=20 percentile or browser benchmark. It establishes
concurrent correctness, not a scan-latency improvement. Both full reports remain
above the 15-second soft target. The original report/drawer p95 results and
Azure-hosted/multi-worker validation gaps remain unchanged. The large
temporary fixture was removed.

Complexity is low-medium relative to the larger maintenance proposal, with
reference-safe deletion and generation correctness the main risks. Reuse these
small projection lifecycle mechanisms if a future CR Usage projection needs
them; do not build a generic transformation engine now. CR Usage replacement
and removal of unused VM Usage collection remain separate future changes.

### Post-review corrections

Review of Slices 1-4 corrected two report defects, validated locally on 2026-12-27:

- Tags without outer braces were discarded, so AKS history billed through EA
  appeared as a complete zero. Both forms now match identically. A read-only
  check on real EA evidence reconciled every pool-tagged row, hour and cost with
  an independent calculation; no customer statistics are retained here.
- Unmatched records searched every current pool. Pools are now indexed by
  subscription and node resource group. The `unmatched` benchmark scenario took
  35.7 s for 1.2 million rows and 1,000 pools, a single local observation.

Matched full-size reports in that run took 105-111 s, slower than the results
above on the same shared host. The 15-second soft target remains missed.

### Evidence extraction during projection

Schema/transformation version 3 moves tag and AdditionalInfo parsing from every
report into the projection. Reports also memoize unit conversion and pricing
buckets in memory for the duration of one request. Upgrading needs one projection
refresh, not a new acquisition; until it completes, report requests fail with the
explicit incompatible-version error.

Local measurements on 2026-12-27, old and new code run back to back on the same
shared host with the 1.2-million-row fixture. API times are single observations
and exclude browser preparation; they are not percentiles:

| Measure | Before | After |
| --- | ---: | ---: |
| Two concurrent full reports | 33.9 / 34.2 s | 13.9 / 13.9 s |
| Partial coverage | 34.9 s | 11.7 s |
| All rows unmatched | 19.2 s | 5.3 s |
| Full projection build (budget 60 s) | 6.4 s | 15.4 s |
| Projection bytes loaded | 40,542,610 | 48,513,082 |

Read-only checks on real EA and MCA evidence produced identical complete report
output before and after. The p95 against the 15-second soft target has not been
remeasured, and response size is unchanged.

A larger independent-maintenance/retention/format-upgrade framework is retained
as [exploratory design](../planning/data-collection-maintenance-exploration.md),
not an implementation requirement. Revisit it only for a demonstrated need
such as physical cleanup independently of any later refresh.

## Outstanding implementation and validation

| Area | Status / missing work |
| --- | --- |
| Acquisition and projection | Implemented and locally validated; no known missing requirement within their approved boundary |
| Report | Slice 3 inventory, historical aggregation, User-scoped endpoint and read-only table/drawer implemented; sizing/pricing simulation remains deferred |
| Report rule verification | Local focused contracts cover authorized matching, coverage, signed arithmetic, conversion quality and list/drawer consistency; synthetic browser evidence is not assistive-technology or live Azure certification |
| Concurrent report reads | Locally resolved by [focused intermediate Slice 4](#intermediate-slice-4-projection-concurrent-reads): lease-free immutable reads, 24-hour retirement grace, reference-safe refresh cleanup and disruptive intentional flush. Two independent full-size report processes both return 200; independent real Blob clients pass lifecycle checks. Hosted multi-worker verification remains deferred |
| Report performance | Local synthetic report p95 66.571 s misses the 15 s soft target; drawer p95 112.0 ms meets its soft target locally. Further profiling/refinement is deferred; no new summary store or index is introduced |
| Scale limits | The documented 1.2-million-record/1,000-current-pool fixture is measured; larger current populations, manifest/source populations and unusually large evidence fields lack representative stress validation. Bounded batches do not bound total manifest metadata |
| Hosted execution | Deferred: Azure Blob/Durable latency/retries, multi-worker behavior, deployment permissions, SAS lifetimes, worker memory and shared temporary-disk capacity |
| Operational access | Local billing success does not establish deployed managed-identity grants |
| Scheduling limitations | Contention groups are not global locks; the acquisition/projection shared gate is atomic. See [scheduling limitations](data-collection.md#scheduling-limitations). |

Do not declare production readiness from local tests or confuse remaining report
validation with missing projection behavior.

## Deferred work

### Data pipeline and performance leads

These are parked options, not prerequisites for local acquisition/projection
completion and not approved changes to current behavior:

- Acquisition-triggered builder runs, longer fallback polling and a downstream
  pipeline UI hierarchy. No generic dependency framework is required.
- Projected file compaction across input shards if measured file-request overhead
  warrants it. Use new immutable Block Blob Parquet files and atomic publication;
  appending to finalized Parquet is not the storage model.
- Larger acquisition targets, parsing/row-group thresholds and read buffers.
  Current [acquisition bounds](cost-details-collection.md#bounded-processing)
  are code defaults, not user-facing settings. Higher targets need disk/memory,
  retry-cost and upload-duration measurements.
- Prefetch/concurrency, predicate/column-aware physical reads and fewer metadata
  round trips, only after profiling the actual consumer. Larger Parquet read
  ranges and coalesced selected row groups are already implemented.
- Cross-run reuse of unpublished acquisition, stage overlap and further Durable
  activity/history optimization; acquisition-specific backlog is maintained in
  [Cost Details deferred work](cost-details-collection.md#deferred-work).
- Optional acquisition row filters or column projection. Read-only EA/MCA probes
  found Marketplace removal low-value for the inspected populations; no filter
  was added. `PublisherType`/`publisherType`, not publisher name alone, is relevant:
  a Marketplace row can have publisher name Microsoft. Acquisition remains
  all-row/all-column.
- Persisted summaries or indexes only if measured report performance needs them.
  Existing Usage collectors and future Usage parity/reuse are separate work.

### Sizing and pricing

The model uses billing-derived uncertainty bounds, not reconstructed exact
concurrency. For an individual dedicated slot held over a complete period,
unused hours are holding hours minus compatible billed compute-hours. Include
fully inactive covered days. Sharing slots across VMs has overlap uncertainty.

For a homogeneous compatible 24-hour bucket with instance-hours A=24, B=24,
C=10 and D=6, total demand is 64 hours, average demand 2.67 and peak concurrency
is bounded by 3 and 4:

| Continuously reserved quantity | Occupied/protected hours | Unused hours | Marginal protected hours |
| --- | ---: | ---: | ---: |
| 2 | 48 | 0 | - |
| 3 | 58-64 | 8-14 | 10-16 |
| 4 | 64 | 32 | 0-6 |

These are theoretical achievable occupancy bounds assuming eligible instances
can consume interchangeable slots. Association and competing demand can reduce
realized protection. Sequential replacements can sustain aggregate demand
without any individual lasting 24 hours. Daily distinct identities are not
measured concurrency percentiles or reusable packed-slot IDs.

The representative-size modeling rule is current size for an existing target,
otherwise the size on its last observed compute day; if several occur that day,
choose the most normalized hours, then ascending normalized size name on ties.
This does not expand the current-inventory population. Preserve original
historical quantities/sizes/costs and expose assumption/provenance; missing
size/zone must not produce an arbitrary precise estimate.

Before implementing scenarios, specify compatible size/zone buckets, existing
ODCR and competing consumers, holding periods, recommendation/default/override
rules, benefit scope and RI/SP availability. Reuse of
[Coverage decisions](odcr-coverage-decisions.md) is proposed: `not_required`
resources remain understandable in inventory but need no automatic scenario;
unmarked-resource defaults and overrides are unresolved.

Candidate pricing strategies are historical mix, 100% RI and 100% SP with
explicit terms/rates. Historical proportions are assumptions, not proof that
spare benefits are available for unused ODCR. Neither RI nor SP guarantees
physical capacity. A separate unused-RI insight may identify potential offsets,
but cannot automatically net unused spend against ODCR or claim no additional
cost without eligible matching, available commitment, period alignment and
coverage of other costs.

### Creation-aware observation and usage-pattern inference

Verify creation timestamps, ARG/API paths, precision and missing-value behavior
per planning type. VM/VMSS `properties.timeCreated` is a candidate; AKS requires
logical-pool creation, not newest node/backing-model creation. Profile update
timestamps are not creation. Disclose incarnation/name-reuse uncertainty.

For forecasts only, observation begins at the latest of lookback start,
committed coverage start and verified planning-target creation, ending at the
selected covered end. Include zero-usage days inside that interval, not dates
before creation. Specify boundary-day handling; no observation must not become
a zero-demand forecast or divide by an empty interval. Do not rewrite history.
Gross holding cost remains chosen quantity times future holding hours times rate.

Parked choices include adjustable lookback, minimum age/usable-history thresholds
and explicit short-history overrides. No thresholds are selected. Withheld
estimates must say not estimated, not zero. Age/history does not establish
ephemeral lifetime or future persistence; do not restore a consecutive-active-day
heuristic. For VMSS/AKS evaluate the planning parent, not ordinary node churn.

Usage-pattern labels could describe recurring partial-day, weekday/weekend,
continuous or variable observed demand, or insufficient history. Define
explainable thresholds, calendar rules, creation-aware zero days and observation
requirements first. Daily data does not prove schedules or start/stop times.
Aggregate variation is not individual-node behavior. No new lifecycle collector
is required for this option.

### Historical identity extensions

- **Historical-only AKS pools under an authorized current cluster:** optionally
  add a scoped list toggle or dedicated historical detail beyond the shared
  unmatched-name/period-hours warning. Require exact subscription/node-RG
  ownership and explicit user
  selection to add history to a current workload. Similar names are not a join.
  Label historical-only, not confirmed deleted; preserve dates/provenance and
  prevent double counting between historical rows and scenarios. Temporary pool
  overlap is observed combined demand, not silently removable churn.
- **Flexible-parent aggregation/former-member history:** direct VM history does
  not establish past membership. Creation profiles, names and timestamps are
  insufficient. Any future aggregate replaces rather than duplicates member
  demand and still requires member CRG association and compatible size/zone.
- **Scope expansion:** ASR targets, general deleted-resource browsing and further
  managed-owner discovery are not part of the planned historical report.
  Reliable new evidence is required before changing exclusions.

### Optional timing enrichment

| Source | Added value | Limit / effort |
| --- | --- | --- |
| Cost Details | Per-instance hours/cost, historical ownership and sizing bounds | No exact overlap |
| VMSS availability metrics | Observed overlap/concurrency profile | Availability is not allocation; reconcile provisioning, zeroes and missing samples |
| Activity Logs | Capacity/lifecycle/maintenance context | Incomplete state reconstruction; a write is not necessarily a create |
| Both enrichments | Stronger timing explanation | Highest collection/reconciliation complexity |

Minute-level `VmAvailabilityMetric` split by `VMName` can add overlap evidence;
it does not replace billed duration. Prefer selected high-impact enrichment when
uncertainty changes a decision, not automatic collection for all VMSS.
Event-based lifecycle reconstruction and maintenance-surge exclusions remain
deferred. Historical billing-source membership collection is not proposed.

## References

- [Cost Details acquisition](cost-details-collection.md)
- [Data Collection](data-collection.md)
- [Coverage resources and evidence](odcr-coverage-resource-types.md)
- [Coverage decisions](odcr-coverage-decisions.md)
- [Usage report](odcr-usage-views.md)
- [Cost Details field definitions](https://learn.microsoft.com/en-us/azure/cost-management-billing/automate/understand-usage-details-fields)
- [ODCR support and limitations](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-overview)
- [AKS CRG integration](https://learn.microsoft.com/en-us/azure/aks/use-capacity-reservation-groups)
- [ARG supported tables and types](https://learn.microsoft.com/en-us/azure/governance/resource-graph/reference/supported-tables-resources)
- [Databricks managed resource-group property](https://learn.microsoft.com/en-us/azure/templates/microsoft.databricks/2024-09-01-preview/workspaces)
- [Flexible VMSS capacity-reservation association](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-associate-virtual-machine-scale-set-flex)
- [Attach/detach Flexible VMSS members](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/virtual-machine-scale-sets-attach-detach-vm)
- [VMSS upgrade policies](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/virtual-machine-scale-sets-upgrade-policy)
- [Capacity reservation overallocation](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-overallocate)
