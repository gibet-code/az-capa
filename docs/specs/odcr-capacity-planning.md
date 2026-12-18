# ODCR capacity planning

## Status and purpose

The [Cost Details acquisition pipeline](cost-details-collection.md) and the
independent VM-category projection builder, storage and loader are implemented
and locally validated. Azure-hosted validation is deferred; local completion is
not production certification.

The planning report, consumer authorization/inventory joins and ODCR business
calculations are **not implemented**. Their contract is recorded under
[planned historical report](#planned-historical-report). Sizing, pricing and
other parked ideas are grouped under [deferred work](#deferred-work).
Existing Coverage and Usage behavior is unchanged.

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

Schema and transformation versions are both 2. Source column names are matched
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

Readers pin the immutable generation manifest with a renewable 60-second
exclusive lease. Readers of one generation therefore serialize; busy/lost
leases surface as errors, not unprotected reads. Retirement acquires the same
lease, removes the entry point, then deletes at most 100 blobs per step while
retaining contributions referenced by active/retired generations. Busy readers
defer reclamation.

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
| Reader renewal | Before/after bounded network reads and during output upload |
| Arrow batch / output row group | At most 8,192 rows |
| Row-group byte target | Approximately 16 MiB Arrow data, checked after a bounded piece |
| Output upload | At most 2 MiB buffers; sequential blocks for larger files |
| Output file population | At most one projected file per input shard; no file for an empty selection |

A piece can exceed the soft Arrow-byte target and slices can retain their input
buffers. Coalescing never spans input files or activity checkpoints. Tail groups
are written only after successful input completion. Truncated reads, changed
ETags and lost leases fail explicitly. Files are disk-backed, not buffered whole
in RAM. Processing has no prefetch or per-file concurrency. Changes to physical
read/row-group sizes do not change versions or repack valid unchanged output.
File-count reduction currently comes from larger acquisition files.

### Loader contract

`CostDetailsProjectionLoader.open(start, end, columns=None)` is an internal
context manager. Dates are inclusive and ordered; columns default to all eleven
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

Consumers use logical coverage/provenance only; backend layout and decoding
remain private. The manifest format and stored schema do not change for this
API boundary, so existing published generations need no rebuild.

Consume batches within the context. A missing entry point before pinning allows
a bounded pointer reread; failure after pinning aborts instead of mixing
generations. Incompatible published versions/cost basis require projection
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
data ready with partial status. Retry through the standard refresh path.

## Validation and supporting evidence

### Automated and local integration coverage

Focused tests cover aliases/nullability, signed/tiny float64 evidence, exact
selection, invalid excluded rows, zero-match contributions, input accounting,
reconciliation/reuse/removals, empty inputs, missing outputs/pages, versions,
atomic publication, stale writers, reader replacement/flush safety, lease loss,
checkpoint retry, opaque cursor binding, pin/cache lifetime, operation gates,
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
| `COST_DETAILS_TEST_BLOB_ENDPOINT` | Loopback Azurite publication, leases and lifecycle in `tests/integration/test_cost_details_projection_azurite.py` |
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
automatic live-resource classification or exhaustive charge predicates:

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

**Not implemented.** This section is the target contract for the next report,
not a description of current endpoints/UI. It is an inventory and
historical-consumption report, not a pricing simulator.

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

Use the established live AVD and Databricks exclusions, with a scope notice for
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

Match history to existing VMs by normalized ARM ID, and to current Uniform
VMSS/AKS pools using proven ownership evidence. For AKS, require a unique exact
subscription/node-RG/pool-name match; cluster-name tags are optional corroboration.
Accept name reuse only as disclosed logical continuity, not proven incarnation.
Reject ambiguous mappings and omit unmatched historical targets. ARM-ID reuse
and current membership do not prove historical incarnation/ownership.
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

### Runtime interpretation and calculations

Runtime, not the builder, owns:

- Authorized inventory, ownership/canonical identities and history matching.
- Running-compute inclusion versus ODCR supply (`ComputeCR`), unused financial
  reservations and non-compute charges.
- Quantity/unit conversion, pricing-model/term normalization, daily/period
  totals and pricing mix.

**Implementation gap to resolve before report calculations:** the exact
running-compute inclusion predicate is not frozen or implemented. A VM/VMSS ARM
type alone is not proof of running demand; explicit `ComputeCR` excludes it,
but missing `UsageType` is not automatically non-compute and `ComputeHR` is not
mandatory on every row. `ChargeType = Usage` is not an exhaustive allowlist.
Validate legitimate fragments and signed corrections without blindly
deduplicating monetary rows.

Bring reusable dimensional time-unit conversion into this repository using its
conventions; there is no implemented report hours-conversion helper yet.
Convert numeric unit factors and compatible time units to `1 Hour`; reject
unknown tokens/incompatible dimensions explicitly. Unit conversion is not
automatic RI normalization or proof of charge semantics.

Historical amortized cost is the sum of `CostInBillingCurrency` on matched
running-compute records, including signed corrections. Exclude ODCR supply and
unused financial reservations. Keep separate currency totals; no implicit
exchange conversion or ActualCost relabeling.

The period pricing mix has PAYG, RI 1y/3y, SP 1y/3y, Spot and Unknown buckets,
with absolute hours, observed-hours percentage and amortized cost by currency.
Normalize terms including `12`/`36`, `1Year`/`3Years` and `P1Y`/`P3Y`.
Unknown model/term stays explicit and within the hours denominator, not PAYG.
Spot history uses source pricing evidence, not current priority. A zero-hours
period has no observed percentage mix; inconsistent/signed quantities must
not create fabricated percentages. Benefit/reservation identity is not required
for this historical mix.

### Table, drawer and performance

| Surface | Required content |
| --- | --- |
| Main table | Resource name/type, current size, prerequisites, shared subscription/region context, period compute-hours, historical amortized cost by currency and coverage warning |
| Resource drawer | Configuration/parent details, actual covered dates, daily hours/cost table and compact period pricing-mix table |
| Uniform VMSS/AKS daily detail | Instance-hours and distinct billed instances where identity evidence is reliable; unavailable otherwise, not zero or billing-row count |

There are no average-hours metrics, weekday/weekend averages, daily pricing
splits, per-instance chart series or concurrency claims in this report.
Aggregate instance-hours may exceed 24 per day and are not per-VM uptime.
Do not clamp them or introduce active-day-only denominators.

Sum unrounded values using stable bounded sums and explicit reconciliation
tolerances. Display hours to two decimals, currency through the shared formatter,
distinct counts as integers and pricing shares to one decimal. Preserve exact
zero versus signed amounts below display precision, such as `<0.01`; rounding
must not silently turn tiny residuals into zero. Rounded shares need not total
exactly 100%.

Compute list totals in one bounded pass over the selected period, not
per-resource downloads, and avoid needlessly repeating the scan for a drawer.
No persisted summaries, speculative indexes or extra serving stores are required.
Before report readiness, select a measurable list/drawer response-time target
and validate cold-load bytes, requests, memory and latency on a large synthetic
all-access population. The builder benchmark is not this end-to-end gate.

## Outstanding implementation and validation

| Area | Status / missing work |
| --- | --- |
| Acquisition and projection | Implemented and locally validated; no known missing requirement within their approved boundary |
| Report | Entire planned contract above remains unimplemented: query/join authorization, interpretation, calculations, endpoints and table/drawer |
| Report decisions still needed | Freeze exact runtime charge predicate, reconciliation tolerances and report response-time targets; verify the projected evidence against those rules |
| Scale limits | Large manifest/source populations and unusually large evidence fields lack representative stress validation; bounded batches do not bound total manifest metadata |
| Hosted execution | Deferred: Azure Blob/Durable latency/retries, multi-worker behavior, deployment permissions, SAS lifetimes, worker memory and shared temporary-disk capacity |
| Operational access | Local billing success does not establish deployed managed-identity grants |
| Scheduling limitations | Contention groups are not global locks; the acquisition/projection shared gate is atomic. See [scheduling limitations](data-collection.md#scheduling-limitations). |

Do not declare production readiness from local tests or confuse the unimplemented
report with missing projection behavior.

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
  expose unmatched billed pool names in the cluster drawer or a scoped list
  toggle. Require exact subscription/node-RG ownership and explicit user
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
