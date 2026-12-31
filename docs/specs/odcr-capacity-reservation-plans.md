# Capacity reservation plans

## Purpose

A plan answers two questions from past usage: how many On-demand
Capacity Reservation (ODCR) slots are worth holding, and what holding them adds
to the bill. It is a financial estimate, not a capacity guarantee, a placement
plan or a forecast of future demand.

It opens from ODCR Coverage; see [user interface](#user-interface). "Capacity" is
always part of the name users see, because "reservations" alone also means Reserved
Instances. Code and routes use the shorter `plan`.

| Part | Owner |
| --- | --- |
| Calculation | [odcr_plan.py](../../services/odcr_plan.py), [odcr_plan_pricing.py](../../services/odcr_plan_pricing.py) |
| Collection and results | [odcr_plan_runs.py](../../services/odcr_plan_runs.py) |
| Selected resources | [odcr_plan_inventory.py](../../services/odcr_plan_inventory.py) |
| Billing history | [odcr_history.py](../../services/odcr_history.py) |
| Metrics | [azure_monitor.py](../../clients/azure_monitor.py) |
| Storage | [odcr_plan_store.py](../../storage/odcr_plan_store.py) |
| API | [odcr_plan_bp.py](../../functions/odcr_plan_bp.py) |
| Drawer | [odcr-plan.js](../../web/js/features/odcr-plan.js) |

Boundaries:

- [Coverage decisions](odcr-coverage-decisions.md) are neither used nor shown.
- Existing ODCRs are not deducted, so following the list could reserve the same
  capacity twice. The notes below the list always state this. When Coverage reports
  backed instances for planned resources, a warning above the list says so with
  their number and names.
- Zone balance is not assessed or flagged. No instance-to-zone history is
  collected.
- Plans are not saved. Closing one discards its changes.

## Terms

| Term | Meaning |
| --- | --- |
| Slot | One reserved instance of a given region, size and zone |
| Running count | Number of instances running at a given moment |
| Slot usage | Share of observed time during which the slot would be occupied |
| 24/7 slot | A slot with usage of at least **90%** |
| Line | One capacity reservation in the shopping list |
| Recommended quantity | Initial quantity of a line |

Slots are ranked: slot 1 is occupied whenever at least one instance runs, slot 2
whenever at least two run, and so on. For running count `n(t)`, usage of slot `j`
is the average over observed time of `min(1, max(0, n(t) - (j - 1)))`.

The 90% threshold is tolerant by design. A VM running 22 hours on five days of a
30-day period reaches 98.6%. One stopped weekend gives about 93%. A
weekdays-only VM gives about 71% and is not 24/7.

## Billing history

Usage and prices come from the [Cost Details projection](cost-details-projection.md),
read only through its loader. Rows of other resources are dropped first.

### Window

- The window is 30 calendar days. It ends on the most recent day that was at least
  `COST_FINALIZATION_LAG_DAYS` old when it was collected, and never later than today
  minus that lag.
- A day is complete when every participating source covers it. Participating sources
  are those enabled and those still holding data.
- On a complete day, no record means no usage. An incomplete day is never treated as
  zero.
- The window is chosen from metadata, then read from the same dataset. If the dataset
  changes in between, it is chosen again, up to 3 times.

### Matching

Each record belongs to at most one selected resource:

| Resource | Match |
| --- | --- |
| VM, including Flexible VMSS members | Same ARM ID |
| Uniform VMSS | Same scale-set ARM ID |
| AKS pool | Same subscription and node resource group, and the `aks-managed-poolName` tag. A cluster tag must agree when present |

- A pool's history includes scale sets it has since replaced.
- Without the pool tag, with conflicting tags, or when several pools match, the record
  is not used. Names are never guessed.
- A name reused by a new resource is the same resource for matching; see
  [observation period](#observation-period).

### Records

- Every matched record counts, including refunds, corrections and duplicates.
- Quantities are converted to hours. A missing quantity or unknown unit is unusable,
  not zero.
- Pricing models are PAYG, RI 1y or 3y, SP 1y or 3y, Spot, and Unknown for anything
  else.

## Recommended quantity

The recommended quantity is the number of slots that would be busy at least 90%
of the time, after sharing where sharing is allowed. It has two steps:

1. **Each resource alone.** Count its own 24/7 slots: 1 or 0 for a VM, and the
   number of slots reaching 90% for a VMSS or AKS pool.
2. **Leftover usage together.** Pool the usage not covered by step 1: part-time
   VMs and occasional extra pool instances. Each additional shared slot that
   reaches 90% is added.

A line's slot usage lists the resources' own slots and the shared slots together,
from most to least used. Part-time usage is not used to fill the short gaps of an
own slot, so unused hours can be slightly overstated, never understated.

A line therefore never recommends less than its resources would separately.
Step 1 measures each resource from its own start, so a recently created 24/7 VM
is not penalized by the days before it existed.

| Two part-time VMs | Slot 1 | Slot 2 | Recommended |
| --- | ---: | ---: | ---: |
| 10 h/day each, same time | 42% | 42% | 0 |
| 10 h/day each, different times | 83% | 0% | 0 |
| 12 h/day each, different times | 100% | 0% | 1 |

Adding one VM that is 24/7 on its own to the last case gives 2 slots for 3 VMs.

### Observation period

- Use the 30-day [window](#window).
- A resource is observed from the latest of the window start and its creation
  date. When no creation date is available, use its first billed day.
- The start day itself is usually partial, so observation begins on the next day
  unless the resource already existed when the window opened.
- Stopped days after that start count as unused time.
- Dates without complete billing coverage are left out of both used and observed
  time. They are never treated as unused.
- At least **14 observed days** are required. Below that, the resource adds
  nothing to the recommendation and is reported as having too little history,
  never as zero demand.

| Resource | Creation date |
| --- | --- |
| VM, including Flexible VMSS members | Resource Graph `properties.timeCreated` |
| Uniform VMSS | Resource Graph `properties.timeCreated` |
| AKS pool | Not available in Resource Graph; use the first billed day. A backing scale set's date is not the pool's, because pools can receive new scale sets. |

A creation date later than the first billed day means the name was reused. Usage
and prices before the current resource existed are not counted as its own.

A resized resource keeps all its past hours for usage, counted under its current
size. Only hours billed at the current size are used for its [price](#prices).

### Prerequisites

A resource can be planned even when it fails ODCR prerequisites, unless the
failure means its past usage or price cannot represent a reservation. Unknown
results count and carry a warning.

| Failed prerequisite | Treatment |
| --- | --- |
| VM size not supported | Left out of the plan, because it would need another size and price |
| Spot | Left out of the plan: its regular price is unknown and evictions can make past usage too low |
| Dedicated host | Left out of the plan, because Azure bills the host rather than the VM |
| Any other | Counts with a warning: only the configuration must change |

Lines show how many of their resources have warnings. The expanded line names
those resources and the reason.

A resource whose size is unknown is also left out, because it belongs to no line.
So is a selected resource that was deleted, is outside the application scope or is
not visible to the user.

Resources left out are summarized once per reason above the list, for example
"3 resources excluded because they run on a dedicated host". Expanding the
summary lists them. They are never shown as zero demand.

### Running count from billing

Billing gives hours per instance and day, not when they ran. With daily instance
hours sorted from highest to lowest and total `H`, the hours occupied by the
first `j` slots lie between:

- the sum of the `j` highest instance hours; and
- the smaller of `H` and `24 x j`.

The first assumes that instances overlap as much as possible, the second as
little as possible. Calculate the recommendation for both. When they agree, the
quantity needs no metrics. Otherwise the result is a range such as 7-8. More
overlap usually gives the lower quantity, but can give the higher one.

A single VM is never ambiguous on its own. Ambiguity appears when several
instances of a VMSS or pool, or several part-time VMs sharing a line, each run
for part of a day.

### Running count from metrics

`VmAvailabilityMetric` resolves ambiguous ranges. It exists on VMs and scale
sets, not on AKS node pools; add up all scale sets of a pool, including replaced
ones already linked to it by billing.

| Aspect | Rule |
| --- | --- |
| Aggregation | `Count`, without splitting by instance. Divide by the minutes in the interval to get the running count |
| Interval | 5 minutes |
| Combination | Add series at the same timestamp before computing slots |
| Trust check | Use the result only when metric hours are within 5% of billed hours; otherwise keep the billing range |
| Retention | 93 days, which covers the 30-day window |

What to know about this metric:

- The metric is 1 or 0 *per instance*. `Average` and `Maximum` over a scale set
  cannot give the number of instances.
- A VM shut down from inside reports 0 but is still allocated and billed. Count
  every reporting instance, not only those reporting 1.
- `Count` works but is not listed among the metric's supported aggregations.
  The trust check is therefore required, not optional.
- Splitting by `VMName` can exceed the 8 MB response limit. The only other
  dimension is `Context`. There is no zone dimension.
- Deleted scale sets return 404 on the per-resource API. The regional batch and
  subscription-level APIs still return their data within retention.
- Very short-lived instances can make metric hours exceed billed hours.

Load metrics automatically during collection for:

- every VMSS or pool with any slot whose usage is ambiguous, not only when the
  recommendation is. The slots above it feed step 2, the + control and the graph;
  and
- every part-time VM, when the selection contains at least two.

Collecting them for all part-time VMs up front means changing the sharing option
never needs another collection.

Metrics are read with the backend managed identity; see
[authorization](#authorization-and-storage). Missing permission, failed requests
or a failed trust check keep the range and say why; they never become zero usage.

Start an unresolved line at the **top** of its range, marked as an estimate. Its
slot usage comes from the same overlap assumption, so quantity, usage and cost
stay consistent. The list opens only once collection has finished.

## Sharing options

| Option | Lines | Step 2 |
| --- | --- | --- |
| Across all subscriptions (default) | Region, size and zone | Across all selected subscriptions |
| Within each subscription | Region, size, zone and subscription | Inside each subscription |
| Not shared (one per resource) | Region, size, zone and resource | Not applied |

Sharing across subscriptions assumes a
[shared capacity reservation group](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-group-share),
an Azure feature in preview when this was written. Azure allows 100 consumer
subscriptions besides the one owning the group. Warn above the list when a line is
used by more than 101 subscriptions, and give its number in the expanded line. The
limit applies to a whole group, so a group holding several lines can reach it sooner.

A selector above the totals changes the option, because it changes them too. It is
hidden for a single resource. The list shows the subscription or the resource, with
its type icon, when it is part of the line. While a new list loads, the previous one
stays visible but can't be edited; a failure keeps it.

More sharing can raise the recommendation slightly, because combined part-time
usage can justify an extra slot. Its benefit is covering the same usage with
fewer slots.

## Zones

ODCR price does not depend on the zone. Zones only divide quantities into lines
that can actually be created.

- **Zonal VM:** its own zone.
- **Resource without a zone:** a separate "no zone" line, because it cannot use a
  zonal reservation.
- **VMSS or pool across several zones:** split the instances running at each
  moment evenly across its configured zones. A minimum of 7 over three zones
  becomes 3 + 2 + 2 and always adds up to the resource's total. Mark these
  quantities as estimates: past instance zones are unknown. When several
  resources leave an extra instance, give each one to the zone that has received
  the fewest, instead of always the first zone. Process resources in a fixed order
  so that the same selection always gives the same lines.
- **Unknown mapping:** an explicit "unknown physical zone" line, never a guess.

Lines use **physical** zones.

## Cost and usage of a quantity

For a chosen quantity, with a 30-day month of 720 hours:

- **Usage** is the average usage of its slots.
- **Unused hours** are the slots' unoccupied hours over the month.
- **Uncovered hours** are running hours above the quantity.
- **Covered** is the share of running hours within the quantity. It is shown as "—"
  without usage, never as 100%.
- **Cost impact** is what the plan adds to, or removes from, the bill; see [prices](#prices).

### Prices

The user chooses how reserved hours are priced:

| Option | Meaning |
| --- | --- |
| Historical mix (default) | The mix of pricing models used in the period |
| PAYG | Pay-as-you-go |
| RI 1y, RI 3y | Reserved Instance |
| SP 1y, SP 3y | Compute savings plan |

```text
cost impact = covered hours x change per covered hour
            + unused hours  x price of an unused hour
```

It is a **what-if, not a bill forecast**: RIs and savings plans already owned are not
deducted. A reservation is billed 24/7, so an RI or savings plan bought for it is fully
used. Uncovered hours keep their price and are not part of the impact, so reserving 0 has
none. Both parts are always shown: a negative impact comes from the pricing model, never
from reserving capacity.

All prices are for **compute only**, without software licences. They come from the billed
hours of the line's resources at their current size, without Spot, and from
[VM prices](vm-prices.md): the customer's own price sheet, never public prices. Every user
of a plan can see negotiated prices for its sizes.

| Hours billed as | Price used |
| --- | --- |
| PAYG | PAYG price of the sheet. A PAYG Windows VM is billed with its licence; this removes it without having to detect Windows |
| Anything else | Billed amortized cost divided by hours |

For each option, the line has two values per hour:

- **Change per covered hour:** average over the line's hours of the chosen price minus
  the price used. Hours already on the chosen model count as zero, so a newer RI price or
  exchange rate never looks like a saving. It is always zero for Historical.
- **Price of an unused hour:** the chosen price of the sheet. For Historical, the average.

Averages are over the hours of the whole line, not per resource. Azure applies an RI hour by
hour to any matching VM, unused reserved capacity included, so nobody can say which RI price
an unused hour would get. RI hours keep their billed price, even when RIs cost more or less
today: some can't be bought any more, and the result would no longer match the bill.

Example with made-up hourly prices: PAYG 0.20, SP 3y 0.12, RI 3y 0.10. Half of the hours are
PAYG and half SP 3y. Three reservations give 1,800 covered and 360 unused hours a month.

| Option | Pricing model change | Unused hours | Impact |
| --- | ---: | ---: | ---: |
| Historical | 0 | 360 x 0.16 = 57.6 | **57.6** |
| PAYG | 900 x (0.20 - 0.12) = 72 | 360 x 0.20 = 72 | **144** |
| SP 3y | 900 x (0.12 - 0.20) = -72 | 360 x 0.12 = 43.2 | **-28.8** |
| RI 3y | 900 x (0.10 - 0.20) + 900 x (0.10 - 0.12) = -108 | 360 x 0.10 = 36 | **-72** |

Rules:

- An RI or savings plan needs a price in the sheet **and** must still be sold.
- An RI not sold or without a price is replaced by the savings plan of the same term, when
  the user keeps **Use a savings plan when an RI is not available** ticked, as it is by
  default. Hours on either of them then keep their price. There is no other replacement.
- When hours come from several billing sources, all must have the same currency and price.
  Otherwise the option is not available, because nobody knows which source will pay for the
  unused hours. Historical stays available.
- When the sheet and the bill use different currencies, prices are converted with the
  latest rate found on the source's PAYG or savings plan rows, for any VM. RI rows are
  ignored: their rate can come from an earlier month.
- Historical keeps billing currencies apart and never combines them. Each currency's cost is
  divided by the hours of the whole line, so an unused hour costs the sum of those amounts.
- Corrections are netted per billing source and pricing model. Fully cancelled hours are
  ignored. If a net is negative, the line has no price: its averages would be meaningless.
- A missing price is **not available**, with its reason. It is never zero, and never replaced
  by another price. Quantities, usage and hours are still shown, and totals say that they are
  incomplete.

One of the notes below the list depends on the option:

- Historical assumes that current discounts also cover the unused hours. That requires spare
  reservation or savings plan commitment, so the real cost can be higher.
- The others price every reserved hour as if bought at this price.

The last note gives the usage period and the months of the price sheets.

## User interface

The plan helps users decide whether a resource needs ODCR coverage, so it is
part of the **ODCR Coverage** tab. It is a separate feature module that needs only
the rows to plan.

- The **Plan capacity reservations** menu in the command bar offers **All filtered
  resources** and **Selected resources**, each with its count. An entry is disabled
  when it has no resource.
- Each row has a calculator button next to the one that edits the decision. Both
  use the selection and filters of the table. The decision drawer is unchanged.
- The table shows no usage or cost.
- AVD and Databricks VMs are planned like other VMs, as Coverage lists them. VMs that
  are constantly recreated, as Databricks does, have too little history, so their need
  is missing from the plan; see [later](#later).
- Leaving Coverage closes the drawer. The static demo has no billing data and hides
  both entry points.

### Drawer

One resource and a selection use the same drawer and layout: title, exclusions,
totals, lines with - and +, then the expanded graph and explanation. The header
shows subscription and region, plus resource group and size for a single resource.
Several subscriptions or regions show the first three, then "and N others".
Regions are ordered by running hours, most first; until those are known, the header
gives only their number. Subscriptions are ordered by selected resources. With
several regions, each has its own section and table in the header's order. Every line
starts collapsed. A single resource hides the sharing option, not the pricing.

While collecting, one progress bar shows the current stage. It fills only when
progress is measured, and otherwise moves without claiming a percentage.

Closing a drawer discards the plan. Ask for confirmation first when the
user has changed a quantity, including when clicking outside or pressing Escape.

A **Pricing** selector sits next to the sharing option, followed by the savings plan
checkbox, which is disabled unless an RI is chosen. A change applies at once, without
confirmation or request, and keeps the edited quantities. Changing the sharing option keeps
the pricing.

**How the price was calculated** is a collapsed section of the expanded line. For each pricing
model, it gives the billed hours, the hourly price used and the one in the price sheet, then
the average, which is the Historical price. The price sheet column is not available for an RI
or savings plan that can't be bought any more. It shows when old RIs explain a difference. A
price that changes during the month keeps its [first value](vm-prices.md).

## Multiple resources: shopping list

| Column | Content |
| --- | --- |
| Size | With the capacity reservation icon, and a warning icon and count when the line has warnings; expands the line |
| Deployment | `Phy Zone N`, `Regional` or `Unresolved`, as in the other tables |
| Quantity | Starts at the recommendation, with - and +. Once changed, a small link shows the recommended quantity and restores it |
| Covered | For the chosen quantity, with a color |
| Uncovered hours | Per month |
| Usage | For the chosen quantity |
| Unused hours | Per month |
| Cost impact | Per month, with the name of the savings plan when it replaces an RI. Its two parts show on hover or focus, or the reason why there is no price |

Lines are ordered by size. The sizes with the most uncovered hours at the recommended
quantity come first, and the zones of a size stay together, regional first. When lines
are split by subscription or resource, each one's sizes are ranked separately. The order
doesn't change when the user changes a quantity, only when the list is rebuilt.

A region with several lines ends with a total row. It counts every line of the region,
including those not shown yet, and follows the current quantities.

Rows stay on one line. Each region shows 50 lines at a time, or a few more to finish a
size, with a centered **Show more** link and the number left. While scrolling, the sharing selector and
the totals stay at the top, with the region title and the table header below them.
Exclusions and warnings scroll away. Small windows keep only the region title.

Totals show reserved instances, covered, uncovered hours, unused hours and cost
impact with its two parts, and the number of lines replaced by a savings plan or without a
price. Totals and warnings always cover
every line. An estimated recommendation shows its range in the expanded line only.

- **Covered colors:** green from 95%, amber from 80%, red below, judged on the
  displayed value. A line whose uncovered hours round to 0 gets no amber or red.
  The recommended quantity counts only slots busy 90% of the time, so a changing
  workload can start mostly unprotected; the color makes that visible without
  changing the recommendation. Totals give the overall share and the number of red
  lines, because an average can hide one.
- **- and + on hover or focus** show how often the reservation concerned is used, then
  one line each for covered, uncovered hours, usage, unused hours and cost impact, with its
  two parts unless the option is Historical:
  the current value, an arrow and the new value. The arrow gives the direction, and
  its color whether the change is good (green) or bad (red). There is no arrow when
  the displayed value stays the same. - removes the least used slot.
- The minimum is 0. Going above the past peak is allowed and shows 0% usage for
  the added slot.
- Line usage hides poor extra slots, so the hover detail is required and must
  also be available from the keyboard.
- Totals follow the current quantities. Currencies are never combined.

The backend returns slot usage once per line. Quantity changes, hover details
and totals do not trigger another request. No option is asked before starting:
the list opens with the default sharing option, which can be changed afterwards
without collecting data again. Changing it rebuilds the lines and resets edited
quantities, so ask for confirmation when the user has changed any.

### Expanded line

- A graph of running count over time with a line at the chosen quantity, drawn with
  the shared ECharts adapter. The gap below is unused capacity; the part above is
  uncovered usage. Small bars have a minimum height, and nothing is drawn as
  uncovered where everything is covered.
- Hovering gives the day's running and uncovered hours, which can exceed 24 when
  several instances run, plus the hour's average and peak when metrics exist.
- The text below states on how many days the line ran, on how many it was not
  covered, and the worst day. It names the source, because daily billing hides
  the time of day. Small nonzero amounts never read as 0. It gives no total hours:
  the list scales a resource observed for part of the window to a full month.
- The number of resources with too little history is stated. They keep a line, at
  quantity 0 when alone, so that the user can still add capacity for them.

The explanation describes the recommendation and does not change with the
quantity. The collapsed line shows no resource or instance counts, because they
would not match the quantity.

## Single resource

- **VM:** one line starting at 1 or 0.
- **VMSS or pool:** one line per zone, and a total.

The plan starts when the drawer opens, through the same API as a selection.
The drawer opens immediately and shows a loading state. An excluded resource
shows its exclusion reason instead.

## Execution and API

A plan has a slow part and a fast part:

1. **Collect** billing hours and metrics once, in the background. Filter billing
   rows to the selected resources before any per-row processing, so that a small
   selection does not cost as much as a full report.
2. **Build** the list from collected data in a normal request, as often as
   options change.

| Method and route | Purpose | Success |
| --- | --- | --- |
| `POST /api/odcr/plans` | Check access and start collecting | 202 |
| `GET /api/odcr/plans/{id}` | Progress, then readiness | 200 |
| `GET /api/odcr/plans/{id}/shopping-list?sharing=` | Build lines for the chosen sharing option | 200 |
| `GET /api/odcr/plans/{id}/running-count?sharing=&lineId=` | Graph data for one expanded line | 200 |
| `DELETE /api/odcr/plans/{id}` | Cancel or discard, for example when the drawer closes | 204 |

Every scenario uses the same sequence, whether one VM, one pool or a selection:
start (202), poll the status until `ready` (200), then get the shopping list
(200). The page needs one flow and one set of loading and error states.

The routes require the User policy and the enabled `odcr` feature. Errors use the
existing `{"error", "message"}` shape: 400 for an invalid body, 404 for an unknown,
expired or other user's plan, and 409 when the list is requested before
collection is ready. A failed
collection is reported by the status route, never as an empty list.

### Start

```json
{"resourceIds": ["<resource-id>", "<resource-id>"]}
```

The 202 response carries `Location` and `Retry-After` headers:

```json
{"planId": "<id>", "status": "running"}
```

A selected resource that was deleted, is outside the application scope or is not
visible to the user doesn't stop the plan. It is listed under `excluded` with
the reason `notFound`, without telling these cases apart, and is never read.

A selection has no maximum. Above 500 VMs, whole subscriptions are read instead of
100 VMs per query, which would use up the user's Resource Graph quota and fail their
other pages.

### Status

```json
{
  "planId": "<id>",
  "status": "running",
  "progress": {"phase": "metrics", "complete": 0.6, "label": "Reading metrics: 12 of 20 requests"},
  "expiresAt": "<UTC-timestamp>"
}
```

`complete` is the share of metric requests done, and null in stages that can't be
measured.

`status` is `running`, `ready` or `failed`. A run is `ready` even if some metrics
could not be used; affected lines are marked as estimates. Without a published
billing projection the run fails with an explanation. It never returns a list of
zero quantities. A failed run returns `error` with a `code` and `message` instead
of `progress`. Codes are `no_billing_data`, `incomplete_billing_data` and
`collection_failed`.

### Shopping list

`sharing` is `all` (default), `subscription` or `none`. It has no effect on a
single resource.

```json
{
  "window": {"start": "<date>", "end": "<date>", "days": 30},
  "existingReservationsDeducted": false,
  "lines": [
    {
      "lineId": "<opaque-id>",
      "location": "westeurope",
      "size": "Standard_D4s_v5",
      "physicalZone": "westeurope-az1",
      "subscriptionId": null,
      "resourceId": null,
      "recommended": {"quantity": 2, "low": 2, "high": 2, "source": "metrics"},
      "zoneSplitEstimated": true,
      "slotUsage": [1.0, 0.97, 0.63, 0.12],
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
      },
      "pricingMix": [{
        "bucket": "RI 3y", "hours": 120.5,
        "used": [{"currency": "EUR", "hourly": 0.1}], "sheet": [{"currency": "EUR", "hourly": 0.11}]
      }],
      "contributions": [
        {"kind": "resource", "resourceId": "<resource-id>", "slots": 2},
        {"kind": "shared", "resourceIds": ["<resource-id>", "<resource-id>"], "slots": 0}
      ],
      "usageEstimated": false,
      "tooLittleHistory": [],
      "metricsIssues": [],
      "warnings": [{"resourceId": "<resource-id>", "code": "proximityPlacementGroup", "status": "Failed"}]
    }
  ],
  "tooLittleHistory": [{"resourceId": "<resource-id>", "observedDays": 5}],
  "excluded": [
    {"reason": "dedicatedHost", "resourceIds": ["<resource-id>"]},
    {"reason": "sizeNotSupported", "resourceIds": ["<resource-id>"]},
    {"reason": "spot", "resourceIds": ["<resource-id>"]}
  ],
  "zoneMappings": [
    {"subscriptionId": "<id>", "location": "westeurope", "logicalToPhysical": {"1": "westeurope-az1"}}
  ],
  "priceSheets": [{"month": "2026-12", "collectedAt": "<UTC-timestamp>"}]
}
```

- `slotUsage` is ordered from most to least used and stops at the past peak.
  Contribution slots add up to the recommended quantity. The browser derives
  quantities, usage, hours and cost from these values; it does not recalculate
  the recommendation.
- `source` is `billing`, `metrics` or `estimate`. `usageEstimated` is also true
  when the quantity is certain but the usage of some slots is not.
- `pricingMix` holds the billed hours behind the price, by pricing model and term, with the
  hourly price used and the one in the price sheet. Either is null when not available.
- `metricsIssues` explains why metrics could not resolve an estimate:
  `billingMismatch`, `accessDenied`, `unavailable` or `noData`.
- Besides prerequisite keys, the warning code `billedHours` means that some
  records had no usable quantity, so usage can be understated.
- `zoneMappings` lets the page switch between physical and logical zones without
  a request.
- `pricing` always has the keys `historical`, `payg`, `ri1y`, `ri3y`, `sp1y` and `sp3y`, so
  that changing the option needs no request. `fallback` exists only on an unavailable RI
  that a savings plan can replace.
- `priceSheets` lists the sheets used. The latest one of each source is used, even when it
  isn't from the current month.
- `unavailable` is one of:

| Code | Meaning |
| --- | --- |
| `noHours` | No billed hours at the current size |
| `negativeHours` | Corrections cancel more hours of a pricing model than the period has |
| `noCost` | The billed hours have no cost |
| `noPriceSheet` | No price sheet collected for the billing source |
| `noPriceList` | The public price list of the region isn't collected |
| `noMeter` | The size has no single meter in the public price list |
| `noPrice` | No price in the price sheet |
| `notSold` | Azure no longer sells this RI or savings plan |
| `noExchangeRate` | No exchange rate on the bill |
| `sourcesDiffer` | The billing sources have different prices |

### Running count

```json
{
  "lineId": "<opaque-id>", "start": "<date>", "intervalMinutes": 60, "source": "metrics",
  "average": [2.0, 2.4, null], "peak": [2.0, 4.0, null]
}
```

It is loaded only when a line is expanded.

Points are hourly when any metrics were read, with the highest five-minute value
as `peak`; otherwise they are daily averages without a peak. Days without
complete billing are `null`. `source` is `mixed` when some part-time usage is
known only per day, so its timing is not visible.

### Authorization and storage

- The start request checks the selected resources with the signed-in user's token,
  App Scope and feature policy **before** any background work.
- The user's token is never passed to background work, because Durable Functions
  persists its inputs. Metrics use the backend managed identity, which needs the
  additional action `Microsoft.Insights/metrics/read` in
  `infra/backend-reader-role.bicep`.
- Collected data is kept in private storage and referenced by plan ID only.
  Resource IDs do not enter the Durable input. See [storage](#storage).
- Every route checks that the caller started the plan, using tenant and
  object ID. Other users receive the same 404 as for an unknown ID.
- Data expires 24 hours after the start. Expired data is refused at once, then deleted
  within about an hour by a [maintenance task](data-collection.md#maintenance-tasks).
  Access is checked at the start only, so this also limits how long a later loss of
  access goes unnoticed.

### Storage

Each plan has its own ID, also used as the Durable instance ID, and its own
folder in the private `odcr-plans` Blob container:

| Object | Content | Written |
| --- | --- | --- |
| `{id}/request.json` | Owner, expiry, and the selected resources with the size, zones, creation date and prerequisites read with the user's access | At start |
| `{id}/status.json` | Progress, readiness or failure reason | During the run |
| `{id}/evidence.json.gz` | Billed hours per day and instance, billed cost and hours per source and pricing model, prices of the planned sizes, metric running counts | Once, when collection ends |

The background job writes its own status, because clearing notifications also
purges finished Durable jobs. Durable is consulted only to detect a job that
stopped without reporting. The user's token, edited quantities, shopping lists
and graphs are not stored; lists and graphs are calculated for each request.
Nothing is shared between plans. The evidence has a format version: a plan made by an
earlier version of the app can't be read, and the user is asked to create it again.

Closing the drawer cancels the run and deletes its folder, even when it has expired. The
maintenance task removes the folders left by a browser closed without closing the drawer.

### Collection

- Read inventory only for the selected resources, with the
  [ownership and prerequisite rules](odcr-coverage-resource-types.md) of Coverage.
- Read metrics with the regional `metrics:getBatch` API, at most 50 resources of
  the same subscription, region and type per call, and up to 32 calls at once.
  It also returns data for deleted scale sets.
- Fewer than 14 completely billed days in the window fails the run with an
  explanation. An enabled billing source that was never collected causes this,
  because no day is complete without it.

`host.json` sets `maxQueuePollingInterval` to 2 seconds, so that a plan starts quickly
when another instance runs the job.

## Open points

| Topic | To decide |
| --- | --- |
| Metrics permission | Confirm in Azure that `Microsoft.Insights/metrics/read` is enough for `metrics:getBatch`; its documentation asks for Monitoring Reader on the subscription |
| Memory | A selection of several thousand resources can use about half of an instance's memory. Simultaneous plans are not limited |
| Speed in Azure | Not measured: storage latency, queue polling and cold starts |

## Later

- Showing what each resource adds to a line, and which have too little history. The
  API returns both.
- Switching between physical and logical zones. The API returns the mappings.
- Letting the user choose the subscription that owns the reservations, which decides the
  billing source paying for unused hours.
- Deducting RIs and savings plans already owned.
- Planning Spot resources, or suggesting a supported size, from price sheet prices.
- Deducting existing ODCRs, and accounting for other consumers of them.
- Planning the members of a Flexible VMSS together. Each is planned as its own VM, so
  an autoscaled set often has too little history and its need is understated.
- Planning workloads whose VMs are constantly recreated, such as Databricks clusters.
  Only current VMs are read, so the hours of deleted ones are ignored and the page
  doesn't say so. First check whether these VMs can use capacity reservations.
- Saving, sharing or exporting plans.
- Showing unused Reserved Instance or savings plan commitment that could offset
  unused ODCR hours.
