# Pricing options for capacity reservation plans

## Status and objective

Approved. [Slice 1](#work-slices) is implemented; the rest is not.

A [capacity reservation plan](../specs/odcr-capacity-reservation-plans.md) prices unused
hours only at the average price of the period. Let the user choose the pricing model and
see what the plan would then add to, or remove from, the bill.

| Option | Meaning |
| --- | --- |
| Historical mix (default) | The mix of pricing models used in the period |
| PAYG | Pay-as-you-go |
| RI 1y, RI 3y | Reserved Instance |
| SP 1y, SP 3y | Compute savings plan |

This is a **what-if, not a bill forecast**. RIs and savings plans already owned are not
deducted.

## Principles

- **Compute only.** Software licences are never included.
- **One source per number.** What VMs cost today comes from the bill, except PAYG. PAYG
  and every new price come from the customer's price sheet.
- **No guess.** Without a price, show "Not available". The only substitution is the
  [savings plan fallback](#savings-plan-fallback).
- **Currencies** are never added together. The only conversion is the one made by the
  bill itself; see [currency](#currency).

## What billing data and price sheets tell us

Checked on EA and MCA data.

| Fact | Consequence |
| --- | --- |
| PAYG, RI and SP prices of a VM size share one meter ID | One join is enough |
| A PAYG Windows VM is billed on its own meter, licence included. With an RI, a savings plan or Azure Hybrid Benefit, its compute is billed on the Linux meter | Always use the Linux meter |
| Unused reserved capacity is billed on the Linux meter, without a licence, even when only licensed Windows VMs use the reservation. Seen on MCA, and the same is assumed on EA | Same |
| Billed PAYG and savings plan prices equal those of the price sheet | PAYG hours can be priced from the sheet |
| Billed RI prices can differ from the sheet, because they were set at purchase | Keep them as billed |
| Dev/Test and regular prices are the same on the Linux meter | The type of subscription doesn't matter |
| MCA sheets can be in another currency than the bill | See [currency](#currency) |
| MCA sheets still list RIs that are no longer sold | A price doesn't prove that an RI can be bought |
| Two downloads of an EA sheet for the same period can differ, one without some VM prices | These prices are not available until a later collection |
| `PayGPrice` in billing data is the public price, before discounts | Never use it |

## Calculation

### Hours and today's price

Use the hours that already define the [rate](../specs/odcr-capacity-reservation-plans.md#rates):
billed at the current size, without Spot. For each pricing model, today's price is:

| Hours billed as | Today's price |
| --- | --- |
| PAYG | PAYG price of the sheet. This removes the Windows licence without having to detect Windows |
| Anything else | Billed cost divided by hours |

Historical therefore needs the price sheet as soon as some hours are PAYG.

### Impact

```text
impact = covered hours x change per covered hour
       + unused hours  x price of an unused hour
```

- **Change per covered hour** is the average, over the hours of the line, of the chosen
  price minus today's price. Hours **already on the chosen model** count as zero: a newer
  RI price or exchange rate must not look like a saving.
- **Price of an unused hour** is the chosen price of the sheet. For Historical it is the
  average of today's prices.
- Uncovered hours keep their price and are not part of the impact. Reserving 0 has an
  impact of 0.
- A reservation is billed 24/7, so an RI or savings plan bought for it is fully used.

With Historical the change is always zero, so the impact is the cost of unused hours.

### Example

Made-up hourly prices: PAYG 0.20, SP 3y 0.12, RI 3y 0.10. Half of the hours are PAYG and
half SP 3y. Three reservations give 1,800 covered and 360 unused hours a month.

| Option | Pricing model change | Unused hours | Impact |
| --- | ---: | ---: | ---: |
| Historical | 0 | 360 x 0.16 = 57.6 | **57.6** |
| PAYG | 900 x (0.20 - 0.12) = 72 | 360 x 0.20 = 72 | **144** |
| SP 3y | 900 x (0.12 - 0.20) = -72 | 360 x 0.12 = 43.2 | **-28.8** |
| RI 3y | 900 x (0.10 - 0.20) + 900 x (0.10 - 0.12) = -108 | 360 x 0.10 = 36 | **-72** |

A negative impact comes from the pricing model, not from reserving capacity. Always show
both parts.

### Savings plan fallback

A checkbox, ticked by default, replaces a missing RI by the savings plan of the **same
term**.

| Chosen | RI has no price or is no longer sold | Same for the savings plan |
| --- | --- | --- |
| RI 1y | SP 1y | Not available |
| RI 3y | SP 3y | Not available |

- Never use PAYG or another term instead.
- Unticked, the line shows "Not available".
- The checkbox is disabled for every other option: they have no fallback.
- On a line using the fallback, hours already on the RI **or** the savings plan of that
  term keep their price.
- The line is marked, for example "SP 3y". The totals say how many lines use the fallback
  and how many have no price.

An RI or a savings plan can be used only when it has a price in the sheet **and** the
public price list still offers it.

### Several billing sources

A VM uses the price sheet of the billing source that billed it, so covered hours are
always exact.

Unused hours are charged to the subscription owning the reservation. When the hours of a
line come from several sources:

- same currency and price in all of them: use it;
- otherwise the option is **not available** for this line. Suggest **Within each
  subscription**.

Historical is an average of the line by definition and stays available, as today.

A later subscription picker, also needed to show logical zones, will name the owner and
so the source.

### Currency

When the price sheet and the bill use different currencies, convert with the
`exchangeRatePricingToBilling` of the source's most recent PAYG or savings plan row.
Never use the rate of an RI row: it can come from an earlier month. Without a rate, the
price is not available.

Billed costs are already in the billing currency and are never converted.

## Collection

Three new pipelines, each doing one job:

| Pipeline | Role | Refresh |
| --- | --- | --- |
| `price_sheet` | Acquires the full price sheet of each billing source | Once per calendar month |
| `price_sheet_projection` | Extracts the VM prices that plans need | Every 15 minutes, when a sheet changed |
| `vm_meters` | Finds the Linux meter of each VM size and region, and which RIs and savings plans are offered | Weekly |

Acquisition and projection are separate, as for Cost Details, so that a later feature can
read other prices from the same sheets without downloading them again. Each such feature
gets its own projection.

### Billing sources

Price sheets use the shared [billing sources](../specs/billing-sources.md). The same switch
applies to usage and price sheets.

- The page gets a **Price sheet** column with the month held, and a warning when it is not
  the current one.
- A price sheet can be flushed for one source, with the
  [flush panel](../specs/data-collection.md#flushing-a-selection).

### Price sheet acquisition

`price_sheet` checks every day which enabled sources don't have the sheet of the current
month, and downloads only those. Otherwise it returns `no_work`. A 30-day schedule would
not follow calendar months, and a failure would wait 30 days instead of one.

A manual refresh always downloads every enabled source again, for example after an
incomplete sheet. The dispatcher must therefore tell the pipeline how a run was started.

| | EA | MCA |
| --- | --- | --- |
| Scope | Billing account and period | Billing profile |
| Period | Current one: others have no RI prices | Current month |
| Request | `pricesheets/default/download` | Same, with `format=csv` |

Azure prepares the report in a few minutes, then returns a signed link to a ZIP of CSV files
of about 70 MB each. Checked with real EA and MCA downloads:

- Poll the `Location` header, at least 10 seconds apart, and follow every `Retry-After`
  header. The link is in `properties.downloadUrl`, under `publishedEntity` on MCA.
- Copy the ZIP to private storage with ranged requests on the same ETag, as for the
  [Cost Details transfer](../specs/cost-details-collection.md#transfer-and-conversion).
- Refuse a ZIP with paths, links, duplicate names or anything other than CSV files.
- Convert one CSV file per step, reading only its part of the ZIP. A failure repeats that
  file only.
- Convert with the PyArrow streaming reader, in blocks of 4 MB. Files can have different
  numbers of rows, and a very small one is valid.

Keep every row and column, as Parquet files, whatever the service. Known prices and
quantities are stored as numbers, dates as dates and everything else as text.

- A successful collection replaces the source's previous sheet, even with fewer rows. The
  run history shows the number of rows, so that a drop is visible. A failure keeps the
  previous sheet.
- Only the latest sheet of each source is kept.
- Features read sheets only through a reader, never through storage paths.
- Acquisition and projection share an operation gate, so a sheet is never replaced while it
  is being read.

### Price sheet projection

Keep rows whose `MeterCategory` is `Virtual Machines`, for these prices:

| `PriceType` | `Term` | Offer | Hourly price |
| --- | --- | --- | --- |
| Consumption | Empty | Regular | `UnitPrice` / units |
| SavingsPlan | P1Y, P3Y | Regular | `UnitPrice` / units |
| ReservedInstance | P1Y, P3Y | None | `UnitPrice` / 8,760 or 26,280 hours |

- The regular offer is `OfferId` = `MS-AZR-0017P` on EA, and `ProductOrderName` =
  `Azure plan` on MCA. Dev/Test rows are ignored.
- The currency is `CurrencyCode` on EA and `Currency` on MCA.
- The number of units comes from `UnitOfMeasure`, such as `100 Hours`. An RI says `1 Hour`,
  but its price is for the whole term.
- Never use `MarketPrice` or `BasePrice`.
- A price that changes during the month has one row per period. Keep the **earliest**
  `EffectiveStartDate`, normally the first day of the month. Don't require the first day:
  an RI can start later, and on EA its date is the day of the download.
- Then identical rows count once, and different prices for the same meter and model give no
  price.
- A missing column fails the build.
- A row with a tier or an included quantity gives no price: none is expected for VMs.

Store one small file per source: meter ID, currency and the five prices, with the period
and the collection date.

- The projection is rebuilt when a sheet, or the version of these rules, changes. Otherwise
  the run returns `no_work`.
- A failed build, or a sheet without any VM price, keeps the previous result.
- Flushing the acquisition doesn't delete projected prices, and the reverse.

#### Reader

Consumers use a reader, as for the
[Cost Details projection](../specs/cost-details-projection.md#loader). They never see
storage paths, file formats or how prices are collected.

- Input: billing sources and meter IDs. Output: the five prices with their currency, and
  metadata.
- Metadata, for each source: price period, collection date and projection date.
- It always returns the **latest available** prices. When the acquisition or the projection
  of a new month fails, these are the prices of the previous month.
- A source without any prices is reported as such. It is never an empty price.

`vm_meters` has its own reader, with the same principles.

### VM meters

A price sheet doesn't contain ARM sizes, and it names regions differently. `vm_meters`
reads the public
[Azure Retail Prices API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices)
once a week. It uses no credential, sends only region names, and is **never** used for
prices.

For each region in scope, store for each ARM size:

| Field | Rule |
| --- | --- |
| Linux meter ID | `Consumption`, `1 Hour`, without Windows, Cloud Services, Spot or Low Priority. Exactly one meter must match, otherwise none is kept |
| RI 1y, RI 3y offered | A `Reservation` price exists for this meter and term |
| SP 1y, SP 3y offered | The `Consumption` price of this meter has this term in `savingsPlan` |

`savingsPlan` is returned only by the preview version of the API, `2023-01-01-preview`.

The API limits requests and can be slow. Read one region at a time, follow `Retry-After`,
and publish each region when it is complete. A region that fails keeps its previous data.

### Billing projection

Add two fields to the [projection](../specs/cost-details-projection.md), empty when the
source doesn't have them, as on EA:

| Field | Source column |
| --- | --- |
| PricingCurrency | `pricingCurrency` |
| ExchangeRate | `exchangeRatePricingToBilling` |

This is a new schema version, so existing data is rebuilt from acquisition.

## Plan

Collection saves, for each resource, hours and cost by billing source, currency and
pricing model, and the prices it needs. Every option is calculated from them, so changing
the option or the sharing never collects data again. A plan keeps its prices until it
expires.

Plans read prices and meters only through their readers. Prices of an earlier month are
used normally, and the page says which month they come from. A source that never had prices
doesn't fail the plan: quantities and hours are shown, and prices read "Not available".

### API

In the shopping list, `pricing` replaces `rates`. It holds every option, so that changing
it needs no request:

```json
"pricing": {
  "historical": {
    "coveredChange": [{"currency": "EUR", "hourly": 0}],
    "unused": [{"currency": "EUR", "hourly": 0.16}]
  },
  "ri3y": {
    "unavailable": "notSold",
    "fallback": {
      "model": "sp3y",
      "coveredChange": [{"currency": "EUR", "hourly": -0.04}],
      "unused": [{"currency": "EUR", "hourly": 0.12}]
    }
  }
}
```

- Keys are `historical`, `payg`, `ri1y`, `ri3y`, `sp1y` and `sp3y`.
- `coveredChange` is an average over all covered hours of the line, so the browser only
  multiplies by hours.
- `fallback` exists only on RI options that are unavailable.
- `unavailable` is one of:

| Code | Shown as |
| --- | --- |
| `noHours` | No billed hours at the current size |
| `noPriceSheet` | No price sheet collected for this billing source |
| `noMeter` | This size was not found in the Azure price list |
| `noPrice` | No price in the price sheet |
| `notSold` | This RI or savings plan is no longer sold |
| `noExchangeRate` | No exchange rate on the bill |
| `sourcesDiffer` | The billing sources have different prices |

`pricingMix` is unchanged. The response also has `priceSheets`, with the `period` and
`collectedAt` of each price sheet used.

### User interface

- A **Pricing** selector sits next to the sharing option, followed by the checkbox **Use a
  savings plan when an RI is not available**. Both are also shown for a single resource.
- A change applies at once, without confirmation, and keeps the edited quantities. A new
  plan starts with Historical.
- The column and the total **Extra cost** become **Cost impact**, per month.
- Hovering or focusing an impact shows two lines, then the total:
  **Pricing model change** and **Unused hours**. The total at the top always shows both
  parts, without hovering.
- The - and + details show the impact and its two parts.
- Lines using the fallback carry its name next to the amount. "Not available" gives its
  reason on hover and focus.
- The note next to the cost depends on the option:
  - Historical: it assumes that current discounts also cover the added hours.
  - Others: it assumes that every reserved hour is bought at this price, and that RIs and
    savings plans already owned are not deducted.
- All amounts are described as compute only, without software licences.
- When prices are not from the current month, a note says so, for example "Prices from
  November 2026".

## Work slices

Each slice can be merged alone.

1. **Billing sources.** Done: shared sources, their page, and flushing a selection.
2. **Price sheet acquisition.** Add the pipeline, its storage and its reader. **Done when**
   real EA and MCA sheets are stored with every row.
3. **Price sheet projection and VM meters.** Add both pipelines and their readers. **Done
   when** projected prices match billed PAYG and savings plan prices.
4. **Prices in plans.** Add the projection fields, the calculation and the API. The page
   shows Historical only. **Done when** the [cases below](#tests) pass.
5. **Screen.** Add the selector, the checkbox and the breakdown.

Then move the lasting rules into the plan, projection, Data Collection and a new price
sheet specification, and delete this document.

### Tests

- The [example](#example), and a line already entirely on the chosen model: change of 0.
- A PAYG Windows VM: neither its covered nor its unused hours include the licence.
- Fallback: RI not sold, RI without price, savings plan also missing, checkbox unticked.
- Two sources with the same price, different prices, and different currencies.
- Sheet and bill in different currencies, with and without an exchange rate.
- A price with two periods in the month, and an RI that starts after the first day.
- A failed new month: the plan uses the previous prices and shows their month.
- Units of 1 and 100 hours, both RI terms, Dev/Test rows ignored, conflicting RI prices.
- A size with no meter, or with several.
- Quantity 0 has an impact of 0 whatever the option.

## To check

- [ ] An EA price sheet is available from the first day of a period. If not, the previous
      one stays in use.
- [ ] Duration of a full read of the public price list from Azure, and outbound access on
      restricted networks.

## Decisions

- Every user of a plan can see negotiated prices for its sizes.
- Access to a source's billing data also gives access to its price sheet, so no new role is
  needed.

## Later

- Keeping past price sheets, if a feature needs price history.
- The subscription picker described in [several billing sources](#several-billing-sources).
- Deducting RIs and savings plans already owned.
- Planning Spot resources, or suggesting a supported size, from price sheet prices.
