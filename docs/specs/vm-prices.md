# VM prices

## Purpose

Two pipelines give features the hourly prices of a VM size, for five pricing models:
pay-as-you-go (PAYG), reservation (RI) 1 and 3 years, savings plan (SP) 1 and 3 years.

| Pipeline | Answers | Source |
| --- | --- | --- |
| `price_sheet_projection` | What does this meter cost this customer? | Collected [price sheets](price-sheet-collection.md) |
| `vm_meters` | Which meter is this VM size in this region? Which RI and SP are still sold? | Public Azure price list |

A price sheet has no ARM size and names regions in its own way, so both are needed. The
public list is **never** used for prices.

| Part | Owner |
| --- | --- |
| Price rules and publication | [price_sheet_projection.py](../../services/price_sheet_projection.py) |
| Meter rules and publication | [vm_meters.py](../../services/vm_meters.py) |
| Requests to the public list | [retail_prices.py](../../clients/retail_prices.py) |
| Reading | [vm_price_reader.py](../../services/vm_price_reader.py), [vm_meter_reader.py](../../services/vm_meter_reader.py) |
| Orchestration | [price_sheet_projection_bp.py](../../functions/price_sheet_projection_bp.py), [vm_meters_bp.py](../../functions/vm_meters_bp.py) |
| Storage | [vm_price_store.py](../../storage/vm_price_store.py), [vm_meter_store.py](../../storage/vm_meter_store.py) |

## Reading

[Capacity reservation plans](odcr-capacity-reservation-plans.md#prices) are the only consumer
today. Consumers use the readers, never storage paths. They always get the latest data available,
even when a newer collection failed, with its dates.

```python
meters = VmMeterReader().read({("Standard_D4s_v5", "westeurope")})
meter = meters.get("Standard_D4s_v5", "westeurope")  # None: no meter, or several
prices = VmPriceReader().read({source_id}, {meter.meter_id})
price = prices.get(source_id, meter.meter_id)  # None: no price at all
```

- `price` has a currency and `payg`, `ri1y`, `ri3y`, `sp1y` and `sp3y`. Each one can be None:
  a missing price is never guessed.
- `meter.offers` lists the RI and SP still sold. Price sheets can list some that aren't.
- `prices.sources` gives the month of the prices and their dates. `prices.missing_sources`
  and `meters.missing_regions` list what was never collected.
- Readers need no operation gate.

## Price rules

Keep rows whose `MeterCategory` is `Virtual Machines`, for these prices:

| `PriceType` | `Term` | Offer | Hourly price |
| --- | --- | --- | --- |
| Consumption | Empty | Regular | `UnitPrice` / hours of `UnitOfMeasure` |
| SavingsPlan | P1Y, P3Y | Regular | `UnitPrice` / hours of `UnitOfMeasure` |
| ReservedInstance | P1Y, P3Y | Any | `UnitPrice` / 8,760 or 26,280 |

- The regular offer is `OfferId` = `MS-AZR-0017P` on EA, and `ProductOrderName` =
  `Azure plan` on MCA. Dev/Test rows and other types or terms are ignored.
- `UnitPrice` includes negotiated discounts. `MarketPrice` and `BasePrice` are never used.
- A price that changes during the month has one row per period. The earliest one is kept. It
  can start after the first day: on EA, the date of an RI is the day of the download.
- Then identical prices count once. Different prices, a zero or missing price, an unknown
  unit, a tier or an included quantity give no price for this model.
- A meter with prices in several currencies is left out. Currencies are never converted.
- A missing column, or a sheet without any VM price, fails the projection.

Prices are for compute only when the meter is the Linux one, which `vm_meters` always gives.
A Windows meter includes the licence.

## Meter rules

For each region, among `Consumption` prices of the public list for `1 Hour`, without tier,
Windows, Cloud Services, Spot or Low Priority:

| Result | Rule |
| --- | --- |
| Meter | The size has exactly one. With several, it has none |
| SP 1y, SP 3y sold | The price of this meter has this term in `savingsPlan` |
| RI 1y, RI 3y sold | A `Reservation` price exists for this meter and term |

`savingsPlan` is returned only by the preview version of the API, `2023-01-01-preview`.

## When

**Prices** are checked when a run of the price sheets ends, and every hour as a
[backup](data-collection.md#dependencies). A source is projected again only when its sheet, or
`RULES_VERSION` in the code, changed. Otherwise the run returns `no_work`. The projection
shares the `price_sheet` [gate](data-collection.md#pipelines), because a refresh deletes the
sheet it replaces.

**Meters** are checked daily at 08:00 UTC. A scheduled run reads the regions never read, then
those read at least 7 days ago. A failed region therefore waits for one day, not one week. A
manual refresh reads every region.

All Azure regions are read, because the [location scope](app-scope.md#location-scope-enforcement)
limits what is shown, not what is collected. Their names come from the location reference, or
from Azure when it isn't collected yet.

## Public price list

The API needs no credential and receives only region names. It must be reachable at
`https://prices.azure.com`; on a restricted network, without it, no VM size has a price.

- Each region is read alone, `VM_METERS_MAX_CONCURRENCY` (5) at once: the next one starts as
  soon as a slot is free. A single list of all regions also works, but it gets slower at
  each page, mixes the regions, and is usable only once complete.
- Azure filters Windows, Spot and Low Priority itself, so that a region needs about 5
  requests. The meter rules check again and don't rely on it.
- Each step reads one page and saves it. A lost connection or a refusal repeats one page,
  after the delay asked by Azure.
- After 30 waits in a row on one page, the run starts no more regions and keeps those
  already read.
- Progress is the share of regions read. Its text gives their number and those being read.
- A region that fails, or suddenly has no VM size, keeps its previous data.

## Storage and flush

| Object | Content |
| --- | --- |
| `price-sheet-projection/current.json` | Published sources, in `COST_DETAILS_BLOB_CONTAINER` |
| `price-sheet-projection/<sourceId>/<runId>.parquet` | One row per meter: currency and five prices |
| `vm-meters/current.json` | Published regions, in `AZURE_REFERENCE_DATA_BLOB_CONTAINER` |
| `vm-meters/regions/<region>/<runId>.json` | Meter and commitments sold, for each size |
| `vm-meters/pages/<region>.json` | Pages read so far in a run |

Each source or region is published alone, and each run ends by deleting unused files.

A flush deletes everything of its pipeline; the next run builds it again. Flushing the price
sheets keeps the projected prices, and the reverse.

## Tests

Tests use only synthetic data. The opt-in test of
[price sheets](price-sheet-collection.md#tests) also runs both pipelines on a local Functions
host.

## Not verified

- Duration and memory in Azure.
