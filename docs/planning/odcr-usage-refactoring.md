# ODCR Usage on billing data

**Status:** Draft. The preparation is done; nothing below [Starting point](#starting-point)
is implemented.

**Issue:** [#15](https://github.com/gibet-code/az-capa/issues/15)

## Objective

Replace the capacity reservation (CR) usage collector with a dedicated projection of
the [Cost Details](../specs/cost-details-collection.md) data, then use it to show what
the Usage tab can't show today: used hours, utilization and the VMs behind them.

Goals:

- Usage and [capacity reservation plans](../specs/odcr-capacity-reservation-plans.md)
  each have their own dataset and can change independently.
- The current Usage results stay the same when the source changes.
- The Cost Management query collector and its settings are removed.

Access to billing data becomes a prerequisite of the app. The `per-sub` collection
method is removed without a replacement.

### Starting point

Already in place:

- The VM usage collector is removed. CR usage is the last user of the Cost Management
  query collector.
- Acquisition and the planning projection run by default. An administrator must still
  enable at least one billing source.

## What billing data tells us

Checked on MCA billing data and against Azure Resource Graph.

| Row | Meaning |
| --- | --- |
| `UsageType = ComputeCR`, resource is a CR | Reserved capacity that was **not used** |
| `UsageType = ComputeHR` with `VMCapacityReservationId` | VM hours that **used** a CR |
| `UsageType = ComputeHR` without it | VM hours outside any CR |

- `VMCapacityReservationId` is a GUID equal to `properties.reservationId` of the CR in
  Azure. Every CR that could be compared matched, with the same VM size.
- `ComputeCR` rows carry both the GUID and the ARM ID. A CR that was always fully used
  has no such row, so its ARM ID must come from Azure.
- `ReservationId` and `ReservationOrderId` in the same column are Reserved Instances,
  not CRs.
- Unused hours and cost were identical to the current collector for every CR, day and
  pricing model over 30 days.
- Used hours can include VMs above the reserved quantity. They are not proof that a VM
  was protected.
- `Virtual Machines Licenses` rows can carry the GUID too. They are software charges
  and are not selected.

**EA is not validated.** No EA data with CRs is available yet. See
[EA validation](#ea-validation).

## Design

### Two projections, one engine

```text
Cost Details acquisition
  -> cost_details_projection   planning, unchanged
  -> odcr_usage_projection     new, for the Usage tab
```

The [builder](../../services/cost_details_projection.py),
[store](../../storage/cost_details_projection_store.py) and
[loader](../../services/cost_details_projection_loader.py) are written for a single
dataset. Give them a small definition instead of copying them:

| Part of the definition | Planning | Usage |
| --- | --- | --- |
| Pipeline ID | `cost_details_projection` | `odcr_usage_projection` |
| Storage prefix | `cost-details-projection/` | `odcr-usage-projection/` |
| Schema and versions | Current values | Own values, starting at 1 |
| Row selection and extracted fields | Current rules | Rules below |

This is not a general transformation framework: two definitions in code, no
configuration. Planning keeps its ID, prefix, versions and stored data, so this change
must not trigger a rebuild.

Durable function names are static, so the usage pipeline has its own orchestrators and
activities, sharing the existing run logic.

`billing_window` and `open_window` are used by both features. Move them out of
[odcr_history.py](../../services/odcr_history.py), which is about planning, into a
shared module.

### Independence

| Separate | Shared |
| --- | --- |
| Dataset, schema and versions | Acquired Cost Details data |
| Schedule, refresh and flush | `cost_details` operation gate |
| Failures and run history | Builder, store and loader code |

- The two builds take turns, because of the gate and because acquisition data has one
  reader at a time. A scheduled build that finds the gate busy is tried again at the
  next check, 5 minutes later.
- Default schedule: every 15 minutes, 5 minutes after planning, to avoid competing for
  the gate at every slot.
- Each build reads the source files again. Expect a full usage build to take about as
  long as a planning build, although its result is much smaller. Building both in one
  pass would be faster but would tie the features together again.

### Rows and fields

Keep a row when `MeterCategory` is `Virtual Machines` **and** either:

- its `AdditionalInfo` has a `VMCapacityReservationId`; or
- its resource is a CR.

The second condition changes nothing on the MCA data checked. It keeps unused hours
correct if a source doesn't provide the GUID.

| Field | Source |
| --- | --- |
| Date, ResourceId, Quantity, UnitOfMeasure | As in the [planning projection](../specs/cost-details-projection.md#selection-and-schema) |
| CostInBillingCurrency, BillingCurrency, PricingModel, Term, ChargeType | Same |
| CapacityReservationId | AdditionalInfo `VMCapacityReservationId` |
| UsageType | AdditionalInfo `UsageType` |
| VmName | AdditionalInfo `VMName` |
| VmSize | AdditionalInfo `ServiceType` |
| EvidenceConflicts | Same rule as planning, for the four fields above |

Tags and the full `AdditionalInfo` text are not stored. Adding a field later means a new
version and a rebuild from acquisition.

Rows are not aggregated. This dataset is much smaller than the planning one, so daily
totals would save little and would lose the VM detail.

Validation, publication, cleanup and retention follow the planning projection.

## Reading rules

### Used or unused

The resource decides, not `UsageType`:

- the resource is a CR: **unused**;
- otherwise, with a `CapacityReservationId`: **used**.

Log a warning with the row count when `UsageType` disagrees. It would mean that the
billing data changed.

### Finding the CR

Add `reservationId = tolower(tostring(properties.reservationId))` to the CR query in
[odcr_usage.py](../../services/odcr_usage.py). Then resolve each GUID in this order:

1. the live CR with this `reservationId`;
2. the ARM ID found on unused rows with the same GUID, for deleted CRs;
3. otherwise, unresolved.

A CR deleted and created again with the same name has a new GUID. Both count under the
same ARM ID, as today.

### Permissions

The projection covers whole billing sources, including subscriptions the user can't
see. The current access rules apply before anything is returned:

- **CR totals** need access to the subscription of the CR. That includes hours used by
  VMs in other subscriptions, as a total only.
- **VM names, IDs and hours** also need access to the subscription of the VM. Others are
  returned as one line, "VMs in subscriptions you can't access", with a number and
  hours.
- **Unresolved hours** have no known CR, so CR access can't be checked. Return them only
  for VMs the user can access and that are in the selected scope, under "Deleted or
  inaccessible reservation". Never return a global unresolved total.
- With a location filter, unresolved hours and deleted groups are left out, as today.

### Dates

Use the same 30-day window as planning: a day counts only when every billing source
covers it and it was settled when collected.

An incomplete day is null, never zero. Today only days before `coverageStart` are null,
in the API and in the browser. Return the incomplete dates in the metadata and use them
in both places. Otherwise group totals would show zero for these days.

A late billing source therefore makes recent totals unavailable. The page must say
which source is late.

### Hours, cost and utilization

- Convert quantities to hours as planning does. A quantity that can't be converted makes
  the day unavailable for that CR.
- `utilization = used hours / (used hours + unused hours)` over the period, null when
  both are zero or a day is unavailable.
- 100% means that no unused capacity was billed. The CR can also be above its reserved
  quantity. Don't use the word "protected".
- Costs remain **unused** costs. The VM cost would be paid without a CR, so it is not a
  cost of the reservation.
- With several currencies, show hours and mark costs as unavailable. Today the whole
  request fails, and several billing sources make this case more likely.

## API and user interface

Keep `POST /api/odcr_usage/list`, its request and its existing fields. Add:

| Where | Field |
| --- | --- |
| Each CR | `usedHours` by day; last day, 7-day and 30-day used hours and utilization |
| `metadata.usage` | Incomplete dates, billing source status, unresolved used hours |

Used hours are not split by pricing model in the first version. The Pricing model
filter keeps applying to unused values only, and utilization is hidden while it is
active, because it would mix two populations.

Add `POST /api/odcr_usage/virtual_machines` for the VMs of one CR over the 30 days: VM,
instance name for scale sets, subscription, hours, and first and last day. It is called
when the user opens a CR, so the list stays small.

In both views, add **Used hours** and **Utilization** for the last 30 days, and the same
columns to the CSV export. A CR row opens its VM list. The default sort and filters
don't change.

When there is nothing to show, say why, with a link to the settings for administrators:

- no billing source is enabled;
- a source can't be read;
- the first collection has not finished;
- the dataset must be refreshed after an update.

## Work slices

Each slice can be merged alone.

### 1. Reusable projection engine

- Add the definition to the builder, store, loader and orchestration.
- Move the billing window to a shared module.
- Replace the checks on the pipeline ID in the dispatcher, the status route and the
  Settings page with a property of the pipeline.

**Done when** planning tests pass unchanged, and an existing planning dataset is reused
without a rebuild.

### 2. Usage projection

- Add the definition, the pipeline and its row in Data Collection.
- Test selection, extraction, reuse, publication, flush, and that flushing or changing
  one projection leaves the other intact.

**Done when** the pipeline runs next to planning. The Usage tab does not use it yet.

### 3. Switch the Usage tab

- Read unused hours and cost from the projection. Move the calculations still needed out
  of [cr_usage.py](../../services/cr_usage.py).
- Apply the date, currency and permission rules, and the new messages.
- Compare with the current collector on real data.

**Done when** hours, cost and pricing models are identical for every CR and day covered
by both, and the page is not slower than today in Azure.

This comparison is the last use of the current collector, so finish it before slice 4.

### 4. Remove the CR collector

| Area | Remove |
| --- | --- |
| Collection | `cr_usage_bp.py`, `usage_refresh.py`, `usage_store.py`, `cost_management.py`, `run_refresh` in `_durable.py`, and what remains of `cr_usage.py` |
| Scheduler | `cr_usage` entry. Keep the `cost_management` contention group: Cost Details and Price sheet still share it |
| Settings | `COST_MANAGEMENT_*`, `CR_USAGE_*`, `USAGE_HISTORICAL_DAYS` |
| Deployment | `costManagement` parameter in Bicep, the portal form and the generated template; `Microsoft.CostManagement/query/read` in the backend reader role |
| Interface | CR usage status and Cost Management settings |
| Tests, HTTP samples | Those of the removed code |

Keep `COST_FINALIZATION_LAG_DAYS`: the billing window uses it. Keep `run_flush`: other
pipelines use it.

Slices 3 and 4 can ship in the same release. To go back, install the previous version,
restore its Cost Management settings and refresh CR usage: its data is collected again
from Azure.

Documentation to update: installation, update, environment variables, app scope, data
collection, both Cost Details specs and the Usage spec. Delete
[Limits of the current collector](#limits-of-the-current-collector) too.

### 5. Used hours, utilization and VMs

- Add `reservationId` to the CR query, the new API fields, the VM route and the interface.
- Update the [demo](../../demo/README.md) data and its contract tests.

**Done when** used hours of all CRs, plus unresolved hours, equal the total in the
projection for a user with full access, and a user with partial access sees none of the
VM details of other subscriptions.

Then move the lasting rules of this plan into the specs, and delete it.

## Updating existing installations

The first billing collection must finish before the switch, so an installation without
Cost Details needs two updates: first to a version that has it, then to this one.

1. Grant the app identity access to billing data, as described in the
   [installation guide](../operations/installation.md#4a-grant-billing-scope-access).
2. Before updating, enable the billing sources and wait for the first collection. This
   can take more than an hour for a large source.
3. Before updating, flush CR usage, because its button disappears. Otherwise delete the
   tables `CrDailyUsage`, `CrUsageCheckpoints` and `CrUsageSummaries` by hand.
4. Remove `costManagement` from custom parameter files. This is a breaking change of the
   deployment template.
5. Update. Usage stays unavailable until the usage projection has been built from the
   data already collected, which takes minutes.

Installations without billing access lose the Usage data. Coverage keeps working.

## EA validation

To do with the first EA billing source that has CRs, before calling Usage supported on EA:

- [ ] `VMCapacityReservationId` and `UsageType` are present, with the same meaning.
- [ ] The GUID equals `properties.reservationId`.
- [ ] Unused hours and cost match Cost analysis in the Azure portal.
- [ ] Hours under a savings plan are not counted twice. The old collector reads EA
      hours from actual costs for this reason. EA data without CRs shows no sign of it in
      the Cost Details files.

If the GUID is missing, unused values still work. Used hours, utilization and VMs must
then show as unavailable for that source, not as zero.

## Risks

| Risk | Answer |
| --- | --- |
| Usage empty after an update | Messages above and update steps |
| EA differs from MCA | Selection doesn't depend on the GUID; checklist above |
| `VMCapacityReservationId` changes: no Microsoft documentation of it was found | Warning on disagreement; unused values don't depend on it |
| Billing data reveals other subscriptions | Permission rules, tested with a restricted user |
| Slow page in Azure | Small dataset; measure in slice 3, before removing the collector |

## Decisions

- Billing access is required at installation, but the app doesn't stop without it.
  Coverage keeps working; Plan and Usage explain what is missing.
- The old collector is removed right after the switch. Its data can be collected again
  if needed.
- The cost of used hours is not shown.

## Limits of the current collector

These facts explain how the collector works until slice 4 removes it. They also explain why
it is replaced rather than improved.

- Azure limits the **number of requests**, not the size of the answer. One day, 30 days by
  day and 30 days by month all cost one request.
- When the limit is reached, `clienttype-requests-remaining` shows `DefaultQuota:0`, and
  `clienttype-retry-after` asks to wait 30 to 60 seconds. The `qpu-*` headers still show
  plenty of budget, so they don't help.
- So ask for the widest period in one request. Splitting by day uses more of the limit:
  keep `COST_MANAGEMENT_TIME_CHUNK_DAYS=0`.
- Prefer `per-billing` when many subscriptions share a billing profile: it needs two
  requests in total.
- Monthly results can't be used for daily values.
- Requests run one after another, because the limit is shared by all of them.
- An interrupted refresh starts again from the beginning: its progress is saved only at the
  end.
- `ResourceLocation` uses billing region names, not Azure location codes, so every location is
  collected.
