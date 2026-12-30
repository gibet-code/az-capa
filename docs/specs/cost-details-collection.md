# Cost Details acquisition

## Purpose

The `cost_details` pipeline downloads the monthly billing data of selected
Enterprise Agreement (EA) accounts and Microsoft Customer Agreement (MCA) billing
profiles, as amortized costs, and stores it privately as Parquet files. The
[projection](cost-details-projection.md) then prepares it for features.

It keeps every returned row and column. It does not depend on the App Scope, on the
`COST_MANAGEMENT_*` settings or on `COST_FINALIZATION_LAG_DAYS`, and does not
replace the CR Usage collector.

| Part | Owner |
| --- | --- |
| Report requests and downloads | [cost_details.py](../../clients/cost_details.py) |
| Sources | [Billing sources](billing-sources.md) |
| Planning, conversion and publication | [cost_details.py](../../services/cost_details.py) |
| Storage | [cost_details_store.py](../../storage/cost_details_store.py) |
| Reading committed data | [cost_details_reader.py](../../services/cost_details_reader.py) |
| Orchestration | [cost_details_bp.py](../../functions/cost_details_bp.py) |

## What is collected

Each refresh requests, for every enabled source, the current month up to today
(UTC) and every previous month within retention that is missing or not final.

- **Retention:** the current month and `COST_DETAILS_RETENTION_MONTHS` previous
  ones, 2 by default and at minimum. Azure allows 13 months of history; asking for
  more is an error. Older months are removed, also for disabled sources.
- **Finalization:** a complete month is final once refreshed on or after
  `COST_DETAILS_FINALIZATION_DAY` of the next month, and is then no longer
  requested. This is a calendar rule, not proof that the invoice is closed. To
  collect a final month again, flush it.

A report is accepted only when its description matches the requested scope, cost
type and dates, and its files the announced count and size. "No data found" is a
valid empty month. HTTP 204 without a description is a failure, because it proves
nothing.

A month's dates are those requested. Azure can add charges later, so they don't
prove that every charge has arrived.

## Flush

Everything, some sources or some months can be deleted; see
[flushing a selection](data-collection.md#flushing-a-selection). A target is a
`<sourceId>` or a `<sourceId>/<month>`, such as `<sourceId>/2026-11`.

A flush needs no billing access, keeps the source and the schedule enabled, and does not
touch the projection. The next refresh collects the missing months of enabled sources
again. Data stored in another format can only be flushed entirely.

## Transfer and conversion

| Step | Bounds |
| --- | --- |
| Download | 8 ranges of 64 MiB at once, checked against the same ETag |
| CSV parsing | 4 MiB blocks ending with a whole record, 8 MiB per record |
| Parquet file | One temporary file per activity, closed at 64 MiB, 512 MiB of CSV or 45 seconds; 96 MiB at most |
| Row group | 8,192 rows or about 16 MiB |
| Upload | 2 MiB per block |

The [converter](../../services/billing_csv.py) parses with PyArrow and is shared with
other billing files. A step can stop after any block, and the next one resumes there.
Neither a whole CSV nor a whole Parquet file is held in memory. Dates are stored as
dates, known amounts as numbers and everything else as text. An invalid header,
date, number or record fails the month.

Each file is followed by a checkpoint, written once. A repeated attempt uses the
first saved result; files of other attempts are ignored, then deleted. The number
of rows read must equal the number written.

## Publication and storage

The months of one source are published together, in one step. If one month fails,
the source keeps its previous data. Other sources are not affected.

Data is in the private `COST_DETAILS_BLOB_CONTAINER`, under `cost-details/`:

| Object | Content |
| --- | --- |
| `current.json` | Published months, current writer and data waiting for deletion |
| `plans/<runId>.json` | Months to collect in a run |
| `runs/<runId>/<sourceId>/<month>/` | Downloads, checkpoints, Parquet files and their description |

Downloads and checkpoints are deleted after publication. Work left by failed runs is
deleted after 48 hours, by a later run. There is no separate cleanup timer.

### Reading committed data

Internal consumers use `CostDetailsReader`, never storage paths:

- `capture()` returns every published month and the source settings. Months are
  opaque values to compare and pass back.
- `open()` gives a session whose `step(month, cursor)` reads one file in batches
  of at most 8,192 rows. Save the returned cursor only with completed work.

A session holds a 60-second lock on its month, renewed while reading. Deletion waits
for that lock, and a lost lock stops the read. A missing file, a wrong row count or a
cursor from another month is an error.

## Operation gate

Acquisition and projection share the `cost_details` gate, for refresh and flush,
manual or scheduled. Only one of them runs at a time, cleanup included. A scheduled
run is skipped and a manual one is refused with HTTP 409. Every step checks that its
run still owns the gate before writing. See
[starting and recovery](data-collection.md#starting-and-recovery).

Acquisition runs daily at 07:00 UTC by default. Without an enabled source it returns
`no_work`.

## Progress and errors

Every month counts equally: 10% for the report, 45% for the download, 40% for the
conversion and 5% for publication and cleanup. A failed month keeps its progress,
and 100% is shown only when everything succeeded.

Waiting for a report is limited to 24 hours and 720 checks. Requests refused by
Azure show their HTTP status in the run history. Other error texts can contain
signed URLs, so they are only in the application log.

## Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `COST_DETAILS_RETENTION_MONTHS` | 2 | Previous months kept; minimum 2 |
| `COST_DETAILS_FINALIZATION_DAY` | 5 | Day of the next month from which a month is final; 1-28 |
| `COST_DETAILS_BLOB_CONTAINER` | `cost-details` | Private container, created on first use |

## Tests

Opt-in tests use only synthetic data and local resources:

| Variable | Test |
| --- | --- |
| `COST_DETAILS_TEST_BLOB_ENDPOINT` | Storage behavior on a local Azurite |
| `COST_DETAILS_DURABLE_TEST=1`, with the endpoint | Whole pipeline on a local Functions host |
| `COST_DETAILS_BENCHMARK=1` | Conversion within 10 s and 256 MiB for 160,000 rows, and transfer sizes |

Downloading eight ranges at once uses about 600 MiB of memory.

## Limits and later options

- Not yet measured in Azure: storage latency, signed URL lifetime, memory and
  temporary disk with several workers.
- Closing months from invoices, reopening a final month, or collecting chosen past
  months.
- Reusing completed months of a run that failed before publication.
- Filtering rows or columns at acquisition.
