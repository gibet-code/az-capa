# Cost Details projection

## Purpose

The projection turns the raw data of the
[Cost Details acquisition](cost-details-collection.md) into a small dataset of
virtual machine charges, ready to be read by features. Today
[capacity reservation plans](odcr-capacity-reservation-plans.md) are its only
consumer.

It selects and normalizes rows. It does not aggregate them, decide who owns a
resource, convert units or check access: consumers do.

| Part | Owner |
| --- | --- |
| Builder | [cost_details_projection.py](../../services/cost_details_projection.py) |
| Selection and schema | [cost_details_projection_schema.py](../../services/cost_details_projection_schema.py) |
| Storage | [cost_details_projection_store.py](../../storage/cost_details_projection_store.py) |
| Loader | [cost_details_projection_loader.py](../../services/cost_details_projection_loader.py) |
| Orchestration | [cost_details_projection_bp.py](../../functions/cost_details_projection_bp.py) |

## Schedule and actions

The pipeline `cost_details_projection` is a separate row in **Settings > Data
Collection**. [Data Collection](data-collection.md) owns scheduling and history.

- It runs every 15 minutes by default. A run without changes returns `no_work`.
- Acquisition never starts it, and flushing or expiring acquisition data does not
  delete projected data. The next successful run applies the changes.
- Flush deletes the projected data only.
- Acquisition and projection never run at the same time; see
  [operation gate](cost-details-collection.md#operation-gate).

## Selection and schema

Only rows with `MeterCategory` equal to `Virtual Machines` are kept. The comparison
is exact, including case and spaces. Nothing else is filtered: refunds,
corrections, duplicates, Spot, unknown pricing models and charges without a
resource all remain.

Source columns are matched case-insensitively, because EA and MCA use different
names:

| Field | Accepted source columns | Type |
| --- | --- | --- |
| Date | Date, UsageDate | date32, required |
| ResourceId | ResourceId, InstanceId | string; empty becomes null, lowercased |
| Quantity | Quantity, ConsumedQuantity | float64 |
| UnitOfMeasure | UnitOfMeasure, Unit | string |
| CostInBillingCurrency | CostInBillingCurrency, Cost | float64, required |
| BillingCurrency | BillingCurrency, BillingCurrencyCode, Currency | string, required, not blank |
| PricingCurrency | PricingCurrency | string; column optional, absent on EA |
| ExchangeRate | exchangeRatePricingToBilling | float64; column optional, absent on EA |
| PricingModel | PricingModel | string |
| Term | Term | string; column optional |
| ChargeType | ChargeType | string |
| AdditionalInfo | AdditionalInfo | string; column optional |
| Tags | Tags | string; column optional |

Values are also extracted from the two text fields, so that consumers never parse
them:

| Field | Source |
| --- | --- |
| AksPoolName | Tag `aks-managed-poolName` |
| AksClusterName | Tag `aks-managed-cluster-name` |
| AksClusterResourceGroup | Tag `aks-managed-cluster-rg` |
| VmName | AdditionalInfo `VMName` |
| VmSize | AdditionalInfo `ServiceType`, the size billed for that record |
| EvidenceConflicts | Comma-separated names of the fields above that hold several different values |

Extracted values are trimmed and lowercased. Tags are accepted with or without
outer braces, because EA omits them. Missing keys and invalid text give null. A
field with conflicting values is null and listed in `EvidenceConflicts`, so it is
never confused with a missing value.

A missing required column or value, columns that disagree for the same field, an
invalid type or date, a non-finite number or a wrong row count fails the whole
build, even when the row would not have been kept. The previous dataset then stays
in use.

## Build

Each run compares every committed source and month with what was projected before:

- Changed months are rebuilt; unchanged ones are reused after checking that
  their files still exist with the expected size.
- Months that no longer exist in acquisition disappear.
- A month without VM charges is kept in the metadata with zero rows, so that "no
  usage" differs from "not collected".
- An unreadable input or setting is an error, never a removal.
- A new schema or transformation version rebuilds everything. Increase it whenever
  the stored result changes.

The new dataset is published in one step, only once every month has succeeded.

Work is split into activities of at most 16 steps, stopping after about 20 seconds.
One step handles one input file and saves a checkpoint, so an interrupted run
resumes where it stopped.

| Bound | Value |
| --- | --- |
| Rows per batch and per row group | 8,192 |
| Row group size | About 16 MiB |
| Download chunk | 8 MiB, into a temporary file |
| Upload chunk | 2 MiB |
| Output files | At most one per input file |

## Storage and lifecycle

The projection shares the private `COST_DETAILS_BLOB_CONTAINER` with acquisition,
under `cost-details-projection/`:

| Object | Content |
| --- | --- |
| `current.json` | Dataset in use, current writer and datasets waiting for deletion |
| `runs/<runId>/checkpoint.json` | Progress of a run |
| `runs/<runId>/manifest.json` | Description of one dataset; never modified |
| `runs/<runId>/contributions/<sourceId>/<month>/` | Projected files and their description |

- Readers take no lock, so any number can read at once. A replaced dataset is kept
  for 24 hours, then deleted by a later run in steps of at most 100 blobs. Files
  still used by another dataset are kept.
- Flush unpublishes at once and deletes without waiting. A read in progress may
  then fail; it never returns partial data silently.
- Unfinished work of failed runs is deleted after 48 hours.
- Only the run owning the current operation can publish or delete.
- There is no separate cleanup timer: without another run, old files remain.

## Loader

```python
with CostDetailsProjectionLoader().open(start, end, columns=["Date", "Quantity"]) as read:
    if read.available:
        coverage = read.metadata
        for batch in read.batches():
            source_id = batch.snapshot.source_id
            records = batch.records
```

Dates are inclusive. `columns` defaults to all fields. Consumers use only these
types, never storage paths:

| Type | Fields |
| --- | --- |
| `ProjectionMetadata` | `generation`, `published_at`, `cost_basis`, `source_settings_revision`, `enabled_source_ids`, `snapshots` |
| `ProjectionSnapshot` | `source_id`, `billing_scope`, `source_generation`, `month`, `start`, `end`, `published_at`, `finalized_at`, `finalization_reason`, `input_row_count`, `row_count` |
| `ProjectionBatch` | `records` (Arrow batch), `snapshot` |

- `metadata` is None only when nothing was ever published.
- Snapshots describe whole months, whatever dates are requested. Use them, not the
  returned rows, to know what was collected. `enabled_source_ids` also lists
  sources without data; snapshots can belong to sources disabled since.
- One read uses one dataset from start to end. Consume batches inside the context.
- A dataset written with other versions must be refreshed first; the loader says so.
- The loader checks no permission. Consumers must limit results to resources the
  user can see.

## Progress

Every month counts equally. Building represents 95%, publication and cleanup reach
98%, and success gives 100%. The run history tells a failed build from a failed
cleanup, after which the new data is already in use. Data waiting for its 24 hours
is reported as `cleanupPending`, not as a failure.

## Billing data to know about

| Fact | Consequence |
| --- | --- |
| EA writes terms as `12` or `36`, MCA as `1Year` or `3Years` | Keep the original text and normalize when reading |
| Units are usually `1 Hour`, but others are allowed | Convert units, never assume hours |
| `AvailabilityZone` does not describe native Azure zones | Past zones are unknown; don't copy the current one backward |
| Flexible VMSS members can be billed without their scale set | Past membership can't be rebuilt from billing |
| A pool's billed instances include replaced ones | The number of names is not the number running at once |

Markers that identify managed services, for features that need them later:

| Service | Fields |
| --- | --- |
| VMSS | `AdditionalInfo.VMName`, `VMSSName`, `ServiceType`, `UsageType = ComputeHR` |
| Databricks | `Vendor = Databricks`; cluster and instance-pool tags |
| AVD | `EmittingService = WVD`, not present on all rows; `cm-resource-parent` tag |
| Machine Learning | `ClusterType`, `EmittingService` |
| Managed DevOps Pools | `EmittingService = CloudTest` |
| Data Explorer | `EmittingService = Azure Data Explorer` |
| Capacity reservation | `UsageType = ComputeCR`: reserved capacity, not a running VM |
| Unused Reserved Instance | `ChargeType = UnusedReservation` |

## Tests

Default tests cover selection, normalization, reuse, publication, concurrent reads,
cleanup and recovery. Opt-in tests use only synthetic data and local resources:

| Variable | Test |
| --- | --- |
| `COST_DETAILS_TEST_BLOB_ENDPOINT` | Local Azurite: concurrent reads, cleanup and flush |
| `COST_DETAILS_DURABLE_TEST=1`, with the endpoint | Acquisition, projection and loader on a local Functions host |
| `COST_DETAILS_PROJECTION_BENCHMARK=1` | 1.2 million rows: build within 60 s, load within 15 s, memory within 512 MiB |

## Limits and later options

- Not yet measured in Azure: storage latency, several workers, temporary disk space
  and very large numbers of sources or months.
- Starting the projection when acquisition ends, instead of every 15 minutes.
- Merging small files, reading files in parallel, or stored summaries, if reading
  becomes too slow.
