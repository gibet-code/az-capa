# Cost details collection (preview)

## Status and related design

Implemented acquisition/conversion prototype, not an ODCR simulator.
[ODCR capacity planning](odcr-capacity-planning.md) records the intended feature
scope, classification findings, sizing model and open decisions.

The intended billing-only acquisition mode differs from the current behavior
below: the prototype still inherits per-subscription/per-billing settings.
Larger transfer chunks and byte-based parent progress are proposals, not
implemented behavior.

## Scope and operation

`cost_details` is an independent collector in Settings > Data Collection. It is
manual by default; administrators can enable its daily cadence. It shares the
Cost Management contention group with the existing usage collectors. It neither
replaces nor writes to VM/CR daily usage tables. No billing data is exposed by a
new report endpoint.

The collector uses the existing Cost Management method, billing IDs, backend
identity and subscription scope. Locations are not a collection filter.
Per-subscription mode generates reports separately per subscription. Per-billing
mode downloads the full billing report; conversion retains only selected
subscriptions when a subscription boundary is configured. Raw staging can
therefore temporarily contain the broader billing scope: restrict storage
access accordingly. Unscoped per-billing mode preserves all rows, including
non-resource charges. Scoped conversion requires a SubscriptionId column.

The backend reader role uses `Microsoft.CostManagement/*/read`, matching the
Cost Management read permissions in the built-in Cost Management Reader role,
rather than Query-only read access. Update existing custom-role deployments.
Billing-account/profile authorization may require billing-role assignment
rather than only the app's management-group role.

## Refresh and finalization

Each refresh requests the entire current month through UTC today minus
`COST_FINALIZATION_LAG_DAYS`, and the entire previous month until it has been
successfully finalized. On or after `COST_DETAILS_FINALIZATION_DAY` (default 5),
a successful full previous-month snapshot is marked finalized. A missed or
failed final refresh is retried on a later run; merely passing the day never
freezes an incomplete month. Older retained unfinished months are also repaired
after a collection gap.

Normal operation needs at most two report generations per scope and cost basis,
not one per day. Polling, throttling retries and ranged downloads are additional
HTTP requests. Initial loads collect previous month and month-to-date; this
preview does not backfill arbitrary historical months. Finalized snapshots are
retained until flush. Later corrections to finalized months require a flush and
reload in this preview.

Each requested month replaces that scope/month's previous snapshot, including
records absent from the replacement. Publication swaps the root manifest only
after all planned reports and conversions succeed. Until then the previous
snapshot remains active. Scope or cost-basis changes require a flush.

## Bounded transfer and conversion

Report generation/polling is serial, with Durable timers for Retry-After.
Receipts containing signed URLs are stored only in private Blob staging, not
passed through orchestration inputs/outputs or logged.

Each transfer activity retrieves at most 8 MiB using HTTP ranges, validates
Content-Range and a stable source ETag, and stages a deterministic Blob block.
The source must support ranges; compressed reports and non-Azure-public Blob
origins fail explicitly. A part supports up to 50,000 blocks (about 390 GiB).
Only complete, size-checked raw blobs proceed to conversion. No full local CSV
or Parquet file is created. Expired source SAS URLs fail the run; a new refresh
requests a new report. Durable activity retries resume bounded steps within
the current orchestration, not a separately started refresh.
Each part uses a child orchestration that continues as new after 128 bounded
steps, so multi-gigabyte inputs do not accumulate unbounded replay history.

Each conversion activity consumes at most approximately 4 MiB of CSV input or
10,000 rows, finishing the current logical record. Records/fields larger than
8 MiB fail explicitly. The source is read in 1 MiB ranges. CSV quoting,
embedded newlines and UTF-8 are preserved. Checkpoints track consumed complete
records, not read-ahead network positions.

Outputs are partitioned by billing Date and split again by bounded conversion
batch. All columns are preserved: Date becomes Arrow date32, known numeric
measures become float64, and other columns (including Tags, AdditionalInfo and
unknown future fields) remain strings. EA MM/DD/YYYY and ISO billing dates are
accepted. The preview does not normalize EA/MCA column aliases or interpret
ownership, quantities, units, benefits or charges.

Each Parquet file has at most 10,000 rows, bounded input bytes, Snappy
compression, statistics and row groups of at most 1,024 rows. Encoded output
size depends on the records; there is no promise that an 8 MiB input produces
an equally sized Arrow representation.

Future consumers should enumerate a published month's shard manifest, select
needed columns, apply filters, and scan Arrow batches/row groups per activity.
They must not load all shards or a whole billing day into one DataFrame.
Per-shard partial aggregates can then be reduced in bounded stages. Acquisition
and conversion are shared, not repeated for each VM/CR consumer.

## Storage contract

Container defaults to `cost-details-preview`; the namespace is always
`cost-details-preview/`, even with a custom container:

```text
current.json
runs/{generation}/{scopeHash}/{month}/manifest.json
runs/{generation}/{scopeHash}/{month}/parquet/source={part}/billing_date={date}/part-{offset}.parquet
```

Paths above are relative to the namespace. `current.json` references complete
scope/month manifests, which enumerate shard paths, dates, row counts and byte
counts. It records cost basis, generation, fingerprint and retrieval time.
Consumers must use manifests rather than listing staging prefixes.

After publication, bounded cleanup removes superseded snapshots and successful
raw/private/checkpoint staging. No downstream consumers pin old generations
yet; a retention/pinning policy is needed before adding concurrent consumers.
Failed-run staging is retained for diagnosis and removed by Flush. Flush deletes
only this collector's namespace in batches, never the container or other data.
There is no automatic expiration of finalized monthly history in this preview.

## Configuration and validation

- `COST_DETAILS_METRIC`: `AmortizedCost` (default) or `ActualCost`; one basis per
  preview dataset, not two downloads for separate consumers.
- `COST_DETAILS_FINALIZATION_DAY`: integer 1-28, default 5 (UTC).
- `COST_DETAILS_BLOB_CONTAINER`: default `cost-details-preview`.
- `COST_FINALIZATION_LAG_DAYS`: reused as the current-month cutoff, 0-28 for
  this collector.

Local development uses the existing Azure login and Azurite connection.
Only outbound access to ARM and the report's signed Blob endpoint is needed;
Azure never connects to Azurite. No export destination is required. A future
export adapter can supply complete source snapshots without changing the
published shard contract.

Large-customer readiness still requires benchmarking real report schemas,
throughput and peak memory, validating deployment permissions, and testing SAS
lifetime against report size. Bounded unit/integration tests do not certify
40 GB throughput or native Linux PyArrow packaging.

A subsequent live, single-month MCA test downloaded 10,015,760,113 CSV bytes
into local Azurite and converted 7,616,023 rows into 2,417 Parquet shards.
Parquet row counts were checked and the snapshot was published. Approximate
timings were 5 minutes preparing, 42 downloading, 32 converting and 3 verifying,
publishing and cleaning up (82 minutes total). The API returned valid empty-body
HTTP 202 polling responses, now handled by the client.

That test used a local driver calling activity bodies for one month, not the
Durable orchestration. It does not validate Azure Durable throughput, restart
behavior, production memory or SAS lifetime for larger reports. Full month
manifest assembly still gathers shard metadata in one activity and needs a
scaling check before claiming end-to-end bounded resource use.
