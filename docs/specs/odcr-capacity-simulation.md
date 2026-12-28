# ODCR capacity simulation

## Status and purpose

Agreed design, partly implemented. The
[calculation engine](../../services/odcr_simulation.py) exists; collection, API
and pages do not. The first version prices with historical rates only; see [rates](#rates) and [open points](#open-points).

The simulation answers two questions from past usage: how many On-demand
Capacity Reservation (ODCR) slots are worth holding, and what holding them adds
to the bill. It is a financial estimate, not a capacity guarantee, a placement
plan or a forecast of future demand.

It keeps the authorization, coverage window and historical matching of the
[historical planning report](odcr-capacity-planning.md#planned-historical-report).
Where it appears is described under [user interface](#user-interface).

Agreed boundaries:

- [Coverage decisions](odcr-coverage-decisions.md) are neither used nor shown.
- Existing ODCRs are not deducted. The page must state this visibly, because
  following the list could otherwise reserve the same capacity twice.
- Zone balance is not assessed or flagged. No instance-to-zone history is
  collected.
- Simulations are not saved. Closing one discards its changes.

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

- Use the report's shared 30-day window.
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
before the current resource existed is not counted as its own.

A resized resource keeps all its past hours for usage, counted under its current
size. Only hours billed at the current size are used for its [rate](#rates).

### Prerequisites

A resource can be simulated even when it fails ODCR prerequisites, unless the
failure means its past usage or price cannot represent a reservation. Unknown
results count and carry a warning.

| Failed prerequisite | Treatment |
| --- | --- |
| VM size not supported | Left out of the simulation, because it would need another size and price |
| Spot | Left out of the simulation: its regular price is unknown and evictions can make past usage too low |
| Dedicated host | Left out of the simulation, because Azure bills the host rather than the VM |
| Any other | Counts with a warning: only the configuration must change |

Lines show how many of their resources have warnings. The expanded line names
those resources and the reason.

A resource whose size is unknown is also left out, because it belongs to no line.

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

Design constraints established with read-only checks:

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
| As much as possible (default) | Region, size and zone | Across all selected subscriptions |
| Within each subscription | Region, size, zone and subscription | Inside each subscription |
| One per resource | Region, size, zone and resource | Not applied |

Sharing across subscriptions assumes a shared capacity reservation group. Azure
limits it to 100 consumer subscriptions; show this when the option is used and
warn when the selection exceeds it.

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

Lines use **physical** zones by default. In logical mode with several selected
subscriptions, the user picks the subscription that will own the reservations,
and lines show that subscription's logical zones. Lines limited to one
subscription use that subscription.

## Cost and usage of a quantity

For a chosen quantity, with a 30-day month of 720 hours:

- **Usage** is the average usage of its slots.
- **Unused hours** are the slots' unoccupied hours over the month.
- **Extra cost** is unused hours multiplied by the line's hourly rate.
- **Uncovered hours** are running hours above the quantity.

Used hours add no cost: Azure bills either the VM or the unused reservation at
the same base rate. Slots used 24/7 therefore add little. The real cost decision
is how far to go beyond them.

### Rates

The first version uses one rate per line: the **average hourly price observed in
the period** for the line's resources at their current size. It is amortized
cost divided by billed hours, without Spot usage or usage of a previous size.

When it cannot be determined, for example when the current size has no billed
hours in the period, cost reads **not available**. Quantities, usage
and hours are still shown, and totals say that they are incomplete. Never use
zero, and never substitute another price.

Rates are kept per billing currency and never converted or combined. When a
line's resources are billed in several currencies, each currency's cost is
divided by the hours of the whole line. An unused hour then costs the sum of
those amounts, shown separately, not the full price once per currency.

State next to the cost that it assumes current discounts also cover the added
hours. That requires spare reservation or savings plan commitment, so the real
cost can be higher.

Price-sheet collection is planned as the next slice. It will add It will add pay-as-you-go,
reservation and savings plan rates. Do not add interim price sources before it.
 and savings plan rates. Do not add
interim price sources before it.

## User interface

The simulation is meant to help users while they decide whether a resource needs
ODCR coverage, so its final place is the ODCR Coverage tab. It is built first in
the **ODCR Plan tab, used as a draft area**. Once refined, it moves to Coverage
and the Plan tab is removed. Build it as a separate feature module that needs
only resource IDs, so the move does not rewrite it.

In the draft Plan tab:

- Remove period compute-hours, historical cost and other billing results from the
  main table and its response. The table then loads inventory only and does not
  read billing data. The billing window and freshness notice moves to the
  simulation.
- Rows behave as in Coverage: clicking a row checks it, with a header checkbox
  for the current page.
- When the page is fully checked and more rows match the filters, offer **Select
  all N filtered resources**. Changing a filter clears the selection, as in
  Coverage.
- A **Simulate** button on each row opens the simulation drawer.
- **Simulate selection** in the command bar opens the shopping list for the
  checked rows.

When moved to Coverage:

- No usage or cost column is added to the Coverage table.
- The existing decision drawer is unchanged. Simulation is a separate row action
  and drawer.
- Coverage lists AVD and Databricks VMs as ordinary VMs, and the simulation
  treats them the same way. The draft Plan tab keeps its current exclusions.

### Simulation drawers

One resource and a selection use the same drawer, with the same layout in the
same order: title, exclusions, totals, lines with - and +, then the expanded
graph and explanation. Only the width differs, with a wider drawer for a
selection. A single resource hides what does not apply to it: the sharing option
and the list of contributing resources.

Closing a drawer discards the simulation. Ask for confirmation first when the
user has changed a quantity, including when clicking outside or pressing Escape.

The pricing mix of the current Plan drawer is kept as a collapsed section,
because it explains the hourly rate. Its daily table is dropped in favor of the
graph.

## Multiple resources: shopping list

| Column | Content |
| --- | --- |
| Region, size, zone | Line identity; plus subscription or resource depending on the sharing option |
| Quantity | Starts at the recommendation, with - and + |
| Usage | For the chosen quantity |
| Unused hours | Per month |
| Extra cost | Per month |

- **+ on hover:** usage and unused hours of the next slot, and its added cost.
- **- on hover:** cost saved and used hours left uncovered. It removes the least
  used slot.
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

- A graph of running count over time with a line at the chosen quantity. The gap
  below is unused capacity; the part above is uncovered usage. State when the
  graph is based on daily billing instead of metrics.
- The resources behind the recommendation and what each adds. These always add
  up to the recommended quantity, for example three 24/7 VMs (3), one pool's
  share of this zone (3) and four part-time VMs sharing (1) for a total of 7.
- Resources with too little history, listed separately. They keep a line, at
  quantity 0 when alone, so that the user can still add capacity for them.

The explanation describes the recommendation and does not change with the
quantity. The collapsed line shows no resource or instance counts, because they
would not match the quantity.

## Single resource

- **VM:** one line starting at 1 or 0.
- **VMSS or pool:** one line per zone, and a total.

The simulation starts when the drawer opens, through the same API as a selection.
The drawer opens immediately and shows a loading state. An excluded resource
shows its exclusion reason instead.

## Execution and API

A simulation has a slow part and a fast part:

1. **Collect** billing hours and metrics once, in the background. Filter billing
   rows to the selected resources before any per-row processing, so that a small
   selection does not cost as much as a full report.
2. **Build** the list from collected data in a normal request, as often as
   options change.

| Method and route | Purpose | Success |
| --- | --- | --- |
| `POST /api/odcr/simulations` | Check access and start collecting | 202 |
| `GET /api/odcr/simulations/{id}` | Progress, then readiness | 200 |
| `GET /api/odcr/simulations/{id}/shopping-list?sharing=` | Build lines for the chosen sharing option | 200 |
| `GET /api/odcr/simulations/{id}/running-count?sharing=&lineId=` | Graph data for one expanded line | 200 |
| `DELETE /api/odcr/simulations/{id}` | Cancel or discard, for example when the drawer closes | 204 |

Every scenario uses the same sequence, whether one VM, one pool or a selection:
start (202), poll the status until `ready` (200), then get the shopping list
(200). The page needs one flow and one set of loading and error states.

The routes require the User policy and the enabled `odcr` feature. Errors use the
existing `{"error", "message"}` shape: 400 for an invalid body, 403 when a
selected resource is not visible to the user, 404 for an unknown, expired or
other user's simulation, and 409 when the list is requested before collection
is ready. A failed collection is reported by the status route, never as an
empty list.

### Start

```json
{"resourceIds": ["<resource-id>", "<resource-id>"]}
```

The 202 response carries `Location` and `Retry-After` headers:

```json
{"simulationId": "<id>", "status": "running"}
```

If any resource is not visible, nothing starts. The maximum selection size is to
be set from measurements.

### Status

```json
{
  "simulationId": "<id>",
  "status": "running",
  "progress": {"phase": "metrics", "complete": 0.6, "label": "Metrics 12 of 20"},
  "expiresAt": "<UTC-timestamp>"
}
```

`status` is `running`, `ready` or `failed`. A run is `ready` even if some metrics
could not be used; affected lines are marked as estimates. Without a published
billing projection the run fails with an explanation. It never returns a list of
zero quantities.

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
      "rates": [{"basis": "historical", "currency": "EUR", "hourly": 0.2}],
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
  ]
}
```

- `slotUsage` is ordered from most to least used and stops at the past peak.
  Contribution slots add up to the recommended quantity. The browser derives
  quantities, usage, hours and cost from these values; it does not recalculate
  the recommendation.
- `source` is `billing`, `metrics` or `estimate`. `usageEstimated` is also true
  when the quantity is certain but the usage of some slots is not.
- `metricsIssues` explains why metrics could not resolve an estimate, for example
  `billingMismatch`.
- `zoneMappings` lets the page switch between physical and logical zones without
  a request.
- `rates` is empty when no price is available. It is a list so that price-sheet
  rates can be added later and switched without a request.

### Running count

The request repeats the sharing option and adds `lineId`. The response holds timestamps, running counts and whether they come from metrics or from
daily billing. It is loaded only when a line is expanded.

### Authorization and storage

- The start request checks the selected resources with the signed-in user's token,
  App Scope and feature policy **before** any background work.
- The user's token is never passed to background work, because Durable Functions
  persists its inputs. Metrics use the backend managed identity, which needs the
  additional action `Microsoft.Insights/metrics/read` in
  `infra/backend-reader-role.bicep`.
- Collected data is kept in private storage and referenced by simulation ID only.
  Resource IDs do not enter the Durable input.
- Every route checks that the caller started the simulation, using tenant and
  object ID. Other users receive the same 404 as for an unknown ID.
- Data expires 24 hours after the start. Expired data is refused immediately and
  deleted by a storage lifecycle rule or a later run. Access is checked at the start only, so
  this also limits how long a later loss of access goes unnoticed.

## Reuse

One engine serves both views; a single resource is a selection of one. It takes
running counts or daily instance hours and returns ranked slot usage. It knows
nothing about rates, zones display or the page.

The projection needs one new extracted column, the **billed VM size** from
`AdditionalInfo.ServiceType`, because the rate uses only hours at the current
size. This raises the projection schema version and requires one projection
refresh, not a new acquisition. The billed instance name is already extracted,
but hours must be added up per instance and day for VMSS and pools.

## Open points

| Topic | To decide |
| --- | --- |
| Limits | Maximum selection size, simultaneous runs per user, metric concurrency and result size |
| Start delay | An idle app checks its Durable queues every 10 seconds at most, once for the run and once for its first activity. Measure this with a lower `maxQueuePollingInterval`, and cold starts, before accepting it for a single resource |
| Drawer width | To be refined in the draft tab |
| Interval | Confirm on several pools that 5-minute and 1-minute data give the same quantities |

## Deferred

- Price-sheet collection (next slice): pay-as-you-go, reservation and savings plan
  rates, and whether an unused reservation is billed without a Windows license.
- Simulating Spot resources as regular ones, after price-sheet collection.
- Choosing a supported size for resources whose size does not support ODCR, after
  price-sheet collection: suggested sizes, and the cost of the change.
- A metrics collector. It is only needed for exact quantities in the main table
  or history beyond metric retention.
- Deducting existing ODCRs and accounting for other consumers of them.
- Saving, sharing or exporting simulations.
- An insight on unused reservation commitment that could offset unused ODCR
  hours. It must not claim zero added cost without matching, available commitment.
