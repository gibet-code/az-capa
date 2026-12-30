# Price sheet acquisition

## Purpose

The `price_sheet` pipeline downloads the price sheet of each enabled
[billing source](billing-sources.md): the customer's own prices, for every Azure service. It
stores them privately as Parquet files, for features that need prices.

It keeps every row and column. Selecting and interpreting prices belongs to the features,
through a projection of their own, such as [VM prices](vm-prices.md).

| Part | Owner |
| --- | --- |
| Requests | [price_sheet.py](../../clients/price_sheet.py), [billing_reports.py](../../clients/billing_reports.py) |
| Collection and publication | [price_sheet.py](../../services/price_sheet.py) |
| Storage | [price_sheet_store.py](../../storage/price_sheet_store.py) |
| Reading | [price_sheet_reader.py](../../services/price_sheet_reader.py) |
| Orchestration | [price_sheet_bp.py](../../functions/price_sheet_bp.py) |

## When

- A scheduled run, daily at 07:30 UTC, collects the enabled sources that don't have the
  price sheet of the current month. Otherwise it returns `no_work`. A failure or a newly
  enabled source therefore waits for one day, not one month.
- A manual refresh collects every enabled source again. Use it when a sheet looks
  incomplete, or to get prices changed during the month.
- An EA sheet belongs to a billing period. When the period of a new month is not open yet,
  the sheet already held is not downloaded again.
- The month of a sheet is read from the sheet itself: the month in which its `Consumption`
  prices start. Azure's answer doesn't give it, and Azure could still return the previous
  month in the first days of a new one. That sheet is then published with its real month,
  and the scheduled runs try again every day until the new month arrives. Reservation rows
  are ignored: on EA they carry the download day. A sheet with no month, or several, fails.

## What is collected

| | EA | MCA |
| --- | --- | --- |
| Scope | Billing account and its latest period | Billing profile |
| Reservation prices | Only in the latest period | Yes |
| Request | `pricesheets/default/download` | Same, with `format=csv` |

Azure prepares the report in a few minutes, then gives a signed link to a ZIP of CSV files
of about 70 MB each.

- Waits between checks are at least 10 seconds and follow the longest delay asked by Azure.
- The ZIP is copied to private storage by ranges, all with the same ETag. The link stays in
  private storage and never appears in results, errors or logs.
- A ZIP with folders, links, duplicate names, encrypted or empty files, or anything other
  than CSV files is refused.
- Progress uses the steps and texts of every [billing report](data-collection.md#progress).
- One step converts one file, reading only its part of the ZIP. A failure repeats that file
  only.
- Prices and quantities are stored as numbers, effective dates as timestamps and everything
  else as text. New columns are kept. An invalid record fails the sheet.

## Publication and storage

Each source is published alone, in one step, once all its files are converted. A failure
keeps its previous sheet and doesn't affect other sources. A new sheet replaces the previous
one even when it has fewer rows; the run history gives the number of rows.

Only the latest sheet of each source is kept, including for sources disabled since.

Data is in the container of `COST_DETAILS_BLOB_CONTAINER`, under `price-sheet/`:

| Object | Content |
| --- | --- |
| `current.json` | Published sheets |
| `runs/<runId>/<sourceId>/manifest.json`, `parquet/` | One sheet |
| `runs/<runId>/<sourceId>/raw/`, `private/`, `files/` | ZIP, signed link and progress of a run |

Every run, even without anything to collect, ends by deleting the files that no published
sheet uses. Stored data in another format is dropped and collected again.

## Operation gate

Refresh and flush hold the `price_sheet` gate, separate from Cost Details. Anything reading
the sheets must hold it too, because a refresh deletes the sheet it replaces.

## Reading

Consumers use `PriceSheetReader`, never storage paths:

```python
reader = PriceSheetReader()
for sheet in reader.sheets():
    for batch in reader.batches(sheet, columns=["MeterId", "UnitPrice"]):
        ...
```

`sheets()` gives the source, agreement type, month, collection date and number of rows.
`generation` changes whenever a sheet is collected again. A sheet replaced while it is read,
or with an unexpected number of rows, is an error, never fewer rows.

## Flush

Everything or some sources can be flushed; see
[flushing a selection](data-collection.md#flushing-a-selection). The target is the source
ID. The next scheduled run collects enabled sources again.

## Tests

Opt-in tests use only synthetic data and local resources. With
`COST_DETAILS_TEST_BLOB_ENDPOINT` and `COST_DETAILS_DURABLE_TEST=1`, the whole pipeline runs
on a local Functions host.

## Not verified

- When Azure offers the sheet of a new month, for EA and MCA. Until then, the previous sheet
  stays in use.
- Duration and memory in Azure.
