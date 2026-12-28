# ODCR capacity planning

## Status and purpose

The [Cost Details acquisition pipeline](cost-details-collection.md) and the
independent VM-category projection builder, storage and loader are implemented
and locally validated. Azure-hosted validation is deferred; local completion is
not production certification.

The ODCR Plan page lists the [authorized current inventory](#planning-inventory-and-history-matching)
and starts simulations from it. This document owns that inventory, the billing
window and the rules matching billed history to current resources. The
[ODCR capacity simulation](odcr-capacity-simulation.md) owns sizing, cost and its
drawer. Other ideas remain under [deferred work](#deferred-work).
Acquisition, Coverage and Usage behavior is unchanged.

An earlier version of the page showed historical hours and cost per resource in
the table and a daily drawer. The simulation replaced it: the table no longer
reads billing data. Its contract and measurements remain in Git history.

Projection readers take no lease, and replaced generations are kept for 24 hours;
see [concurrent reads](#intermediate-slice-4-projection-concurrent-reads).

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

Schema and transformation versions are both 4. Source column names are matched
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
| VmSize | AdditionalInfo `ServiceType`, the size billed for that record |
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
context manager. Dates are inclusive and ordered; columns default to all seventeen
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

The following non-identifying findings constrain history matching; they are
not additional implemented builder rules:

| Evidence | Consequence |
| --- | --- |
| EA/MCA alias and term representations differ; examples include EA `12`/`36` and MCA `1Year`/`3Years` | Preserve native terms; normalize explicitly when reading. Absence of one pricing bucket in a sample does not mean unsupported. |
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

## Planning inventory and history matching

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
In-scope resources with Failed/Unknown prerequisites remain visible. Visibility is
not proof of reservation eligibility; the simulation owns what it
[excludes](odcr-capacity-simulation.md).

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
There is no deleted-resource toggle or initial per-instance drilldown.

### Coverage window and partial data

Use one shared rolling 30-calendar-day target window. Its end is the earlier of:

- the newest settled coverage date across participating sources: a day counts only
  when it was at least the configured billing lag old when it was collected; and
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
The simulation uses complete dates only, and fails with an explanation when there
are too few. It never treats an incomplete date as zero.

Acquisition publishes successful sources independently; projection publishes one
complete derived generation. Combine legitimate resource/day records across
sources and retain provenance. A resource can move between billing sources:
do not assign it permanently to one or infer source membership from missing rows.
No per-resource completeness model or historical billing-source membership
collector is required. Completeness is relative to configured/retained sources,
not proof that no charges exist in an unconfigured former account.

### Reading billed history

Consumers use only `CostDetailsProjectionLoader.open` and its public types. They
do not import projection stores or interpret paths, shards or leases.
Authorized inventory is established before the join; internal loader access is
never authorization.

Discover the window through a metadata-only open at the billing-lag cutoff,
without consuming batches, then reopen the calculated inclusive range. Verify
that the served generation still matches. Allow at most three attempts on
generation changes; continued churn fails explicitly. Never mix generations.

Stream one bounded batch at a time, and drop rows of other resources before any
per-row work. Match each record to at most one authorized resource. Read
failures are errors, not empty results.

Implementation owner: [history matching](../../services/odcr_history.py).

### Record interpretation

- Include every matched VM-category record. Do not filter on `PricingModel`,
  `ChargeType` or `AdditionalInfo.UsageType`. Preserve fragments, refunds, signed
  corrections, zero-cost records and duplicates.
- Convert quantities with [core/units_of_measure.py](../../core/units_of_measure.py)
  to `1 Hour`. A missing quantity or unsupported unit is unusable evidence, not
  zero hours. Conversion is not reservation normalization.
- Cost is `CostInBillingCurrency` from amortized data. Keep currencies separate.
- Pricing buckets are PAYG, RI 1y/3y, SP 1y/3y, Spot and Unknown. Compare model
  and term tokens case-insensitively after trimming. Terms include `12`/`36`,
  `1Year`/`3Years` and `P1Y`/`P3Y`. `OnDemand` maps to PAYG, `Reservation` and
  `SavingsPlan` to RI and SP for a recognized term, `Spot` to Spot. Everything
  else is Unknown, never PAYG, and is not discarded.
- Spot history uses the billed pricing model, not the current priority.

### Plan page

**ODCR Plan** sits between **ODCR Coverage** and **ODCR Usage**. It is a draft area
for the simulation and will be removed once that moves to Coverage; see
[user interface](odcr-capacity-simulation.md#user-interface) for selection and
simulation actions.

`POST /api/odcr/plan` uses the existing Global Filters request shape and the User
policy and ODCR feature guards. The schema-version-2 response is
`{count, value, metadata}`: canonical inventory rows, plus prerequisite
definitions, request dimensions, scoped exclusion counts and the scope notice.
It reads no billing data. Owners are the
[inventory](../../services/odcr_plan_inventory.py),
[service](../../services/odcr_plan.py) and
[HTTP adapter](../../functions/odcr_plan_bp.py).

Discovery uses five caller-token ARG families: VMs, Uniform VMSS, AKS pools, AVD
registrations and Databricks workspaces. A conflicting pool node resource group
cannot authorize a historical join, and conflicting VM incarnations cannot
establish an AVD exclusion.

The table uses the identity columns, order, links, copy actions and Log/Phy
switch of ODCR Coverage, followed by Prerequisite status and the simulation
action. The checkbox and Name stay frozen horizontally. Local filters are
Subscription, enabled Business Context fields, Resource group, Region,
Deployment, Size, Resource type and Prerequisite status, with search and Reset.
They narrow the loaded rows without another request. Coverage decisions are
neither shown nor edited.

Below the table, a compact notice gives the number of excluded AVD VMs and
Databricks resources, with an expandable **Why excluded?** explanation: AVD is
outside the supported workflow for maintaining capacity-reservation associations,
not technically prohibited from using ODCR, and Databricks workspace-managed
compute is outside the supported planning workflow. Counts describe
caller-visible resources in the applied global scope. Local filters do not change
them.

## Intermediate Slice 4: projection concurrent reads

Implemented and locally validated. "Report" in this section means the earlier
historical report, which was the projection's consumer when these checks ran. The
simulation reads through the same loader.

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
| Plan page and simulation | Implemented and locally validated; remaining work is listed in the [simulation spec](odcr-capacity-simulation.md) |
| Concurrent reads | Resolved locally by [Slice 4](#intermediate-slice-4-projection-concurrent-reads). Hosted multi-worker verification remains deferred |
| Scale limits | The documented 1.2-million-record/1,000-current-pool fixture is measured; larger current populations, manifest/source populations and unusually large evidence fields lack representative stress validation. Bounded batches do not bound total manifest metadata |
| Hosted execution | Deferred: Azure Blob/Durable latency/retries, multi-worker behavior, deployment permissions, SAS lifetimes, worker memory and shared temporary-disk capacity |
| Operational access | Local billing success does not establish deployed managed-identity grants |
| Scheduling limitations | Contention groups are not global locks; the acquisition/projection shared gate is atomic. See [scheduling limitations](data-collection.md#scheduling-limitations). |

Do not declare production readiness from local tests.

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

See [ODCR capacity simulation](odcr-capacity-simulation.md). It uses historical
rates only; price-sheet rates are the next slice.

### Historical identity extensions

- **Historical-only AKS pools under an authorized current cluster:** optionally
  add a scoped list toggle or dedicated historical detail. Require exact subscription/node-RG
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
  managed-owner discovery are not included.
  Reliable new evidence is required before changing exclusions.

### Optional timing enrichment

| Source | Added value | Limit / effort |
| --- | --- | --- |
| Cost Details | Per-instance hours/cost, historical ownership and sizing bounds | No exact overlap |
| VMSS availability metrics | Observed overlap/concurrency profile | Availability is not allocation; reconcile provisioning, zeroes and missing samples |
| Activity Logs | Capacity/lifecycle/maintenance context | Incomplete state reconstruction; a write is not necessarily a create |
| Both enrichments | Stronger timing explanation | Highest collection/reconciliation complexity |

The [simulation design](odcr-capacity-simulation.md#running-count-from-metrics)
uses `VmAvailabilityMetric` for ambiguous ranges only, checked against billed
hours. Automatic collection for all resources remains deferred.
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
