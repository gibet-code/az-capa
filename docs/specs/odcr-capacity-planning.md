# ODCR capacity planning (deferred design)

## Status and purpose

The [Cost Details acquisition pipeline](cost-details-collection.md) is
implemented. The builder, loader and planning report described here are
deferred and are not implemented by that acquisition slice. The first-report
contracts define future behavior; sizing/pricing extensions remain separate
future work. Existing Coverage and Usage contracts are unchanged.

Goal: quickly estimate the cost and protected capacity of holding On-demand
Capacity Reservations (ODCR), with useful defaults and later user refinement.
Capacity guarantees are distinct from Reserved Instance (RI) and Savings Plan
(SP) discounts.

## Journey and first slice

Proposed journey: **Coverage -> Plan -> Usage**.

- Coverage records whether protection is needed and assesses current eligibility
  and association.
- Plan evaluates quantities, unused reservation-hours and incremental cost.
- Usage measures actual unused reservations after deployment.

The first iteration is an inventory and historical-consumption report, not a
pricing simulator:

1. List otherwise in-scope current resources, including Failed/Unknown
   prerequisites, with one resource-type icon/label, recorded
   period compute quantity and cost. Keep ownership/parent details in the drawer
   or tooltip rather than separate classification columns.
2. Keep current resources without usage visible. Within complete cross-source
   committed coverage, no matching records means zero recorded usage/cost; no VM lifecycle
   reconstruction is required to distinguish nonexistence from deallocation.
3. Open daily usage detail on selection; distinguish individual VMs from
   aggregate resources.
4. Do not expose a deleted-resource toggle. Historical instances enrich existing
   planning resources; they do not create additional planning rows.

Quantity/pricing scenarios and recommended defaults are later increments.
The first report must distinguish compute-hours, current instance counts and
distinct billed identities; none is interchangeable with measured concurrency.

Agreed default history is one shared rolling 30-calendar-day target window.
Its end is the earlier of the newest committed billing coverage date across
participating billing sources and today minus the
consumer's configured billing lag, not the last finalized calendar month.
Start is end minus 29 days, inclusive.
Read across monthly snapshots as needed; acquisition remains monthly. Show actual
covered dates and freshness, use only committed coverage, and do not zero-fill
unavailable dates or dates beyond the cutoff. If retained coverage is shorter,
show that shorter history explicitly rather than claiming 30 days. User-adjustable
lookback controls remain deferred.

Acquisition/retention is independently defined as current month plus N previous
calendar months (N defaults to 2, environment override, minimum 2).
Initial collection and re-enablement fill missing history within that retention,
not a consumer-dependent backfill window. This supports 30 days plus the current
maximum lag of 28 days when collection succeeds; show any actual collection
gaps explicitly. See
[retention and initial history](cost-details-collection.md#retention-and-initial-history).

An older source does not move the shared window backward. Show partial coverage
for the report when any participating source lacks coverage, and history unavailable for a source
without a committed snapshot. If none has a committed snapshot, historical data
is unavailable. Within each source's committed coverage, absent matching
resource/day rows still mean zero for that source, but a complete cross-source
resource total requires all participating sources to cover the date. See the
[resolved reporting-window decision](#reporting-window-across-billing-sources).
Collection requests data through today without applying billing lag; lag is a
consumer concern. In-progress refreshes do not advance committed coverage.

Reusing [Coverage decisions](odcr-coverage-decisions.md) is proposed: resources
marked `not_required` remain understandable in inventory but need not have an
automatic reservation scenario. The exact default treatment of unmarked
resources and manual overrides is still open.

## Agreed population and identity

Current Azure inventory is the default population, not historical billing.

| Workload | Planning unit |
| --- | --- |
| Customer-managed standalone VM | Individual VM |
| Flexible VMSS instance | Individual VM, retaining its parent relationship |
| Standalone Uniform VMSS | Scale set |
| Standard VMSS-backed AKS node pool | Node pool, linked to its backing VMSS models |

Reuse the [canonical Coverage identities](odcr-coverage-resource-types.md):
normalized VM ID, standalone Uniform VMSS ID, or
`{clusterId}/agentPools/{poolName}`. The four displayed resource types are VM,
Flexible VMSS instance, Uniform VMSS and AKS node pool. Flexible membership
changes the presentation type, not the VM identity. Prefer that resource type
over an additional Flexible column/filter; aligning Coverage's presentation is
future work, not an already implemented change.
AKS backing VMSS and instances must not double count
their canonical pool. No new AKS-specific sizing source or pool-option analysis
is proposed. ASR targets are outside first scope.

Retain historical compute consumption only for:

- Existing standalone or Flexible-instance VMs, matched by normalized VM ARM ID.
- Existing Uniform VMSS and AKS pools, including former instances and replaced
  backing VMSS where historical ownership can be established.

An ARM ID can be reused after recreation, and current membership must not be
silently projected backward in time. State incarnation/ownership uncertainty.
Unmatched historical planning resources are not actionable in this iteration.
Flexible-parent aggregation and former-Flexible-member reconstruction are deferred.

Known unsupported managed compute is excluded from sizing and estimate totals.
Proposed notice:

> Lists in-scope VMs, Flexible VMSS instances, Uniform VMSS and standard
> VMSS-backed AKS node pools, including resources with Failed or Unknown ODCR
> prerequisites. Listing does not confirm reservation eligibility.
> AVD session hosts and other managed compute,
> including Databricks, Azure Batch, Azure Machine Learning, Managed DevOps
> Pools and Azure Data Explorer, are outside this module's initial scope.

AVD exclusion is a product-scope choice because individually maintaining CRG
associations through scaling is outside this iteration, not a claim that Azure
technically prohibits ODCR for AVD VMs. Known excluded compute is omitted from
planning totals and explained by a scope notice, not a business `not_required`
decision. Distinguish unsupported ownership from remediable prerequisites.

Otherwise in-scope resources with Failed or Unknown
prerequisites remain visible with explicit prerequisite status. Include their
matched historical hours/cost in the historical report and its totals under
the same usage/cost rules; historical reporting is separate from eligibility
for later automatic reservation scenarios. Agreed owner/product exclusions
remain unchanged.

Disclose that these totals are not the complete VM-compute bill. Managed-service
CRG support not found in public documentation is an unverified integration,
not proof that support is technically impossible. Per-resource prerequisites
still apply, including supported SKU, deployment/placement restrictions and
exclusion of Spot from ODCR demand. An ARM Compute type alone is insufficient
to establish ODCR eligibility.

## Ownership must work without billing

Maintain separate dimensions for ARM type, workload ownership, technical
eligibility, business coverage decision, historical demand and pricing.
Classification requires provenance and uncertainty, not generated-name guesses.

### Initial live query families

Run these through the app's paginated REST ARG helper with explicit discovered
subscription batches (at most 500 per request), not implicit Azure CLI scope:

1. `Resources`: `microsoft.compute/virtualmachines` and
   `microsoft.compute/virtualmachinescalesets` with explicit
   `properties.orchestrationMode =~ 'Uniform'`. Project scalar `id`, subscription,
   resource group, name, location, size, zones, required eligibility/configuration
   fields, ownership tags, VM `properties.vmId` and
   `properties.virtualMachineScaleSet.id`. A VM with that parent reference is a
   Flexible instance; omit Flexible parent rows.
2. `Resources`: `microsoft.containerservice/managedclusters`, including
   `properties.nodeResourceGroup` and `properties.agentPoolProfiles`. Expand
   standard `VirtualMachineScaleSets` pools and create canonical pool IDs.
   Match backing VMSS by exact subscription, node RG and `aks-managed-poolName`,
   retain zero-scale pools, and suppress matched VMSS rows.
3. `DesktopVirtualizationResources`: session-host VM ARM IDs and incarnation
   GUIDs, for current AVD exclusion.
4. `Resources`: `microsoft.databricks/workspaces` and
   `properties.managedResourceGroupId`, for exact managed-RG exclusion.

Generic resource-group `managedBy` enumeration is not part of this initial
design. Neither are ComputeResources VMSS-child queries, CRG supply, metrics,
Activity Logs or billing required merely to display the list. Those distinctions
do not remove the need for appropriate evidence in later protection assessment.
The simplified ownership queries cannot guarantee exclusion of every unfamiliar
service that materializes ordinary Compute VMs.

### AVD

ARG `DesktopVirtualizationResources` exposes
`microsoft.desktopvirtualization/hostpools/sessionhosts`.

- `properties.resourceId` links to the Compute VM.
- `properties.virtualMachineId` links to the VM incarnation GUID.
- The session-host ARM ID identifies its parent host pool.

Join the VM ID to `Resources` for configuration and compare the GUID with
`properties.vmId` to detect stale registrations. Corrected complete-visible-scope
probes confirmed these links and also found registrations without visible VMs.
This is sample validation, not a guarantee of complete visibility across scopes.

Historical billing can identify AVD through `AdditionalInfo.EmittingService =
WVD`. A valid `cm-resource-parent` host-pool tag is additional ownership evidence.
The marker is not present on every charge row: inspected resources had both
marked and unmarked rows, including rows before their first observed marker.
Do not propagate classification arbitrarily
backward in time. Windows Client BYOL and VM naming are not authoritative.

### Databricks and other managed Compute resources

For live Databricks classification, join workspace
`properties.managedResourceGroupId` to the VM/VMSS resource group. The resource
group's `managedBy` can provide a diagnostic reverse owner link, but is not an
initial query dependency. Use normalized exact IDs,
not a `databricks-*` resource-group naming convention.

Probes found matching forward/reverse workspace links and confirmed live
Databricks classification, including changes between inventory snapshots.
VM-level `managedBy` alone is insufficient: it could be empty even for VMs in
managed-application resource groups.

Iteration-one decision: use the established live Databricks and AVD exclusions,
with no additional speculative managed-owner exclusions. Other provider types
are already outside the selected Compute VM/Uniform VMSS population. Collected
billing-only markers do not reliably classify live resources without billing;
an unfamiliar resource-group `managedBy` value does not establish ODCR
incompatibility. Do not exclude all managed groups: AKS has a supported integration.

Unfamiliar services materializing ordinary Compute resources may remain listed.
This is an accepted classification limitation, not a blocker requiring more
collection. Missing owner visibility is not proof of customer management, and
the scope notice must not imply that every listed resource has confirmed
end-to-end ODCR support. Revisit exclusions only with reliable new evidence.

### Authorization and missing history

Agreed authorization design: reuse Coverage's scope/authorization pattern, as
used for Coverage decisions. Establish the authorized current inventory
server-side, then join and return only the matching historical usage. Do not
expose the broader collected billing dataset. Historical child detail follows
the authorized current parent's boundary; aggregate without unnecessarily
disclosing former names.

Backend billing access and subscription membership alone are not authorization
to disclose costs or member identities. Verifying and reusing Coverage's actual
mechanism, including scope changes, is implementation work rather than a new
authorization-model design gap; no new permissions system is proposed.

Trust successfully committed pipeline snapshots as complete and accurate for
their declared source/covered dates. Report-level date coverage requires all
participating billing sources, independently of resources. Within that coverage, fill absent matching
resource/day compute records with zero usage/cost without investigating whether
the resource existed or was deallocated. Do not add a per-resource completeness
model. Dates outside published coverage or a report with no committed snapshot
remain unavailable, not fabricated zeroes. A failed refresh does not invalidate
an older committed snapshot; retain its covered dates and retrieval metadata.
Current inventory remains visible. Subscription filtering alone does not solve
resource-level access or ARM-ID incarnation ambiguity.

## Billing evidence

EA/MCA schemas can expose the following evidence. Field presence is not
guaranteed on every record; missing evidence must remain explicit.

| Billing resource/source | Useful evidence |
| --- | --- |
| VMSS aggregate | `AdditionalInfo.VMName`, `VMSSName`, `ServiceType`, `VCPUs`, `UsageType = ComputeHR` |
| AKS-backed VMSS | `VMProperties = Microsoft.AKS.Compute.AKS.Linux.Billing`; `aks-managed-poolName` tag |
| Databricks VM | Ordinary VM ARM ID; `Vendor = Databricks`, `databricks-instance-name`, cluster or instance-pool tags |
| AVD VM | `EmittingService = WVD`; sometimes a host-pool parent tag |
| Batch pool | Account/pool names, individual `VMName`, node type and SKU |
| ML workspace | Worker/pool identity; `ClusterType` and `EmittingService` distinguish clusters, compute instances and managed inference |
| Managed DevOps pool | `Microsoft.DevOpsInfrastructure/pools`; `EmittingService = CloudTest`; VM/VMSS names |
| Data Explorer cluster | `Microsoft.Kusto/clusters`; `EmittingService = Azure Data Explorer`; VM/VMSS names |
| Compute capacity reservation | CRG/CR ARM ID; `UsageType = ComputeCR`, not running VM demand |
| Unused financial reservation | `ChargeType = UnusedReservation`; reservation ARM ID or no resource ID |

Databricks ownership can be available through tags while
`AdditionalInfo.VMName` and `VMProperties` are null. Cluster membership and
instance-pool membership are not interchangeable. An explicit historical cluster
tag is stronger than guessing a cluster from its VM name.

Billing rows are not instance counts. A single VM can have several rows across
RI/SP/on-demand benefits. Deduplicate identity and aggregate legitimate compute charge
segments; do not blindly deduplicate identical-looking monetary rows.

Validate EA/MCA schema aliases, charge type, units, pricing-model/term normalization,
adjustments and resource incarnation handling before treating quantity as
physical instance-hours. Separate ComputeHR, ComputeCR, unused financial
commitments and non-compute charges. Zone evidence may be unavailable.

The inspected EA/MCA compute records did not provide usable native Azure
historical zone placement. Microsoft's
[Cost Details field definitions](https://learn.microsoft.com/en-us/azure/cost-management-billing/automate/understand-usage-details-fields)
describe `AvailabilityZone` as deprecated AWS-connector metadata, not native
Azure placement evidence. Do not build Azure zone attribution around that
column or silently project current inventory zones onto historical usage.
Later zone-compatible sizing requires explicit evidence or visible assumptions.

For time-unit normalization, use dimensional conversion
(`get_quantity(source_uom, quantity, '1 Hour')`), not an assumption that all
quantities already represent single hours. It handles numeric unit factors and
compatible time units and rejects unknown tokens or incompatible dimensions.
Bring the required logic into this repository using its conventions rather than
depending on a local external path. This is a unit conversion, not automatic
RI-normalization adjustment or proof of charge semantics. Keep legitimate
pricing fragments and signed corrections; surface invalid units explicitly.

Exclude unused financial reservations from initial demand and cost totals.
Park a later, separately labeled insight showing unused RI cost/benefit that
could offset ODCR costs. A "no additional cost" claim requires verified eligible
matching, benefit scope, available commitment and period alignment, including
unused ODCR eligibility and any costs the RI does not cover. Unused RI spend
alone is not proof of reusable capacity or guaranteed savings; do not mix it
into physical demand or automatically net it against estimates.

### Representative size assumption

For modeling, apply one representative VM size per resource over the selected
period, rather than reconstructing each historical resize:

1. If the resource exists, use its current inventory size.
2. Otherwise, use a size from its last observed compute-usage day in the period.
3. If that day contains multiple sizes, sum normalized compute-hours by size and
   choose the size with the most hours; break ties by ascending normalized size
   name so results are deterministic.

This is a forward-looking modeling assumption, not a correction of billing
history. Preserve original row-level sizes, quantities, dates and actual billed
costs; do not rewrite historical costs as though the representative size had
actually been used. Expose the chosen size and its provenance. Missing current
or historical size is an evidence gap, not permission to choose an arbitrary SKU.
This rule does not expand the current-inventory population or enable deleted
resource browsing; it also applies to historical contributors to current targets.

## Evidence and interpretation limits

Inventory queries must use explicit authorized subscription batches and
continuation tokens. Resource-page pagination does not establish that an
implicit CLI subscription scope was complete.

Historical billing identities absent from current inventory do not prove
deletion or resource authorization. Match historical AKS models only through
the documented current-pool identity rules; do not turn each historical model
into an extra planning target. Historical churn matters only when it informs
an existing authorized target.

### Parked extension: historical pools under an existing cluster

Not part of iteration one. Consider exposing billed pool names that no longer
appear in an existing, authorized cluster's current inventory. For example, a
user planning `<current-pool>` could explicitly include historical usage from
`<historical-pool>` if it represents the same intended workload.
Do not infer that relationship from similar names or merge the usage by default.

Candidate association uses an exact subscription/node-RG match to one current
cluster and the historical pool-name tag. Exact subscription/node-RG/pool-name matches to
one current pool can already contribute history to that pool; cluster-name tags
are optional corroboration, not required joins. Name reuse across recreations
is a logical-continuity assumption, not proven incarnation identity.

Two presentation options remain open:

- Show historical-only pools in the current cluster's planning drawer, allowing
  explicit selection of additional history for a current pool/scenario.
- Offer a scoped "show historical pools" toggle in the original list, but only
  for clusters that still exist and are authorized. Label rows "historical only /
  not in current inventory", not confirmed deleted.

Historical-only rows must not imply current eligibility, configuration or
protection. Record explicit selections and provenance, preserve original usage
dates and source size/zone evidence, and prevent the same usage being counted both as
an independent historical row and as added demand in a scenario. Overlapping
temporary/replacement pools represent observed combined demand; any alternative
normalization must be an explicit assumption, not silent removal of overlap.
Enforce authorization before exposing historical names or costs. Do not revive
a general deleted-VM/cluster browser or infer ownership for unmatched node RGs.

Historical VMSS can have a current cluster's node RG but a pool-name tag absent
from current pools. Backing-VMSS identities are not distinct
logical-pool counts. IDs without a current cluster node-RG match stay outside
this proposed extension.

### Flexible-instance billing attribution

Direct VM compute rows may omit a Flexible parent's identity, even when the
current member exists and related non-compute records are available. Creation
profiles, similar names and timestamps do not prove historical membership.
Do not add cross-meter membership reconstruction in the first report.
Current ARG membership plus direct per-VM billing supports individual-instance
rows; parent aggregation/former-member attribution remains deferred.

A parent's creation profile is not proof of uniform member CRG association.
Member-level evidence and compatible size/zone remain necessary for any later
aggregate. Such an aggregate must replace member demand, not double-count it.
Reuse the current
[Coverage prerequisite rules](odcr-coverage-resource-types.md#configuration-prerequisites);
neither an allocated-ID count nor one SKU flag independently guarantees
protected capacity.

## Cost-Details-only sizing model

Recommended first approach: billing-derived estimates with uncertainty ranges,
not reconstructed exact concurrency.

### Individual VM

For one dedicated reserved slot held over a complete period, unused hours are
holding-period hours minus compatible billed compute-hours. For example, 720
held hours and 400 compatible VM-hours imply 320 unused reservation-hours.
Include fully inactive days, not only days with usage. Within committed covered
dates, absent matching records count as zero under the pipeline trust rule.
Apply the representative-size assumption above for modeling; do not
present it as observed historical size compatibility or actual ODCR consumption.

Sharing fewer reserved slots across several standalone VMs reintroduces the
same overlap uncertainty as VMSS.

### Later estimation: creation-aware observation and insufficient history

Missing evidence to collect before estimation: verify the available creation
timestamp, ARG projection/API path, precision and missing-value behavior for
each planning type. Compute VM/VMSS `properties.timeCreated` is a candidate;
availability across all targets is not yet established. For AKS the required
evidence is the logical pool's creation time, not its newest backing VMSS or
node creation time. Profile update timestamps are not resource creation times.
Record timestamp provenance and incarnation/name-reuse limitations.

For projection only, observation starts at the latest of selected lookback
start, committed billing coverage start and verified planning-resource creation.
Observation ends at the selected covered end, not automatically today's date.
Zero-usage dates inside that window still count; dates before creation do not
dilute utilization. Do not rewrite historical totals. Creation outside the
covered window can leave no observation; do not turn that into a zero-demand
forecast or divide by an empty interval. Daily billing and sub-day creation
timestamps also require an explicit boundary-day treatment, not invented
intraday precision.

Do not classify current resources as "Ephemeral" or "Standard" using the
original script's consecutive-active-day heuristic. An inventory anchored on
resources existing today cannot observe their eventual lifetime; short history
is not an ephemeral-workload classification. Use deterministic known-owner/scope
exclusions (for example Databricks), not inferred lifetime, to omit known
out-of-scope managed workloads. This is not exhaustive ephemeral detection.
Creation-adjusted utilization is not evidence that a workload will persist.
For Uniform VMSS/AKS, assess age/history at the planning-parent level so ordinary
instance replacement does not make an established workload look new.

Parked design options for the estimation iteration, not agreed defaults:

- User-adjustable lookback controls beyond the agreed rolling 30-day default.
- A minimum resource age and/or minimum usable observation duration before
  proposing an automatic quantity or including it in automatic cost estimates.
  Age alone does not guarantee sufficient usage history or workload longevity.
- An explicit user override for short-history resources, with the extrapolation
  assumption and observation duration visible.

Keep such resources in the first iteration's inventory and historical report.
An estimate withheld for insufficient history must be labeled as excluded or
not estimated, not represented as zero cost. Age/history thresholds address
insufficient evidence for extrapolation, not ephemeral detection; no additional
lifecycle collector or ephemeral-resource classifier is proposed.

Gross reservation holding cost remains quantity times future holding hours
times rate. Creation-aware extrapolation changes projected demand, utilization
and unused/incremental-cost estimates, not the price of holding chosen capacity.

### Iteration two: inferred usage patterns

Add a "Usage pattern" column/filter based on the same daily billing history:
recurring partial-day usage, weekday/weekend pattern, continuous usage,
variable usage or insufficient history. These describe observed demand, not
confirmed start/stop schedules, automation or ephemeral-resource classification.
Daily totals cannot establish start/stop times or intraday overlap.

Define explainable thresholds, minimum usable observation requirements and
weekday/weekend calendar rules before implementation; none are selected yet.
Show supporting averages, consistency and observation duration in the drawer.
Use zero-filled days within committed coverage and account for verified creation
boundaries so pre-creation dates do not masquerade as scheduled downtime.
For Uniform VMSS/AKS, label the inference as aggregate demand variation, not
individual-node start/stop behavior. The result informs continuously held ODCR
scenarios; it does not prove a workload will follow the pattern in future.
No new metrics/lifecycle collector is required and iteration one is unchanged.

### Aggregate demand

Distinct instance identities establish an upper bound on concurrent instances,
not an exact peak or a guarantee of reusable packed slot IDs. Replacements,
repairs and scaling can introduce new identities without overlap.

For one complete 24-hour day in a compatible, homogeneous bucket:

| Instance | Hours |
| --- | ---: |
| A | 24 |
| B | 24 |
| C | 10 |
| D | 6 |

Total demand is 64 instance-hours, average demand is 2.67, and peak concurrency
is bounded by 3 and 4. C/D can overlap or run separately.

| Continuously reserved quantity | Occupied/protected hours | Unused hours | Marginal protected hours |
| --- | ---: | ---: | ---: |
| 2 | 48 | 0 | - |
| 3 | 58-64 | 8-14 | 10-16 |
| 4 | 64 | 32 | 0-6 |

These are theoretical achievable occupancy bounds assuming eligible instances
can consume interchangeable reserved slots; association and competing demand
can reduce realized protection. A/B establish full-day billed-instance evidence.
Full-day instance count is conservative: sequential replacements can sustain
continuous aggregate demand without any individual instance lasting 24 hours.

Do not present daily distinct identities as measured concurrency percentiles.
Show period totals/ranges, daily detail and the marginal protection/cost of the
next slot. Prefer recommendations robust to either end of the range.

### First-iteration daily presentation and averages

Use a daily table in the resource drawer, one row per day
for the planning resource. Show compute-hours and historical amortized cost;
for Uniform VMSS/AKS, label the quantity instance-hours. Distinct billed
instances are supporting daily context where usable instance identities exist,
not a substitute for hours or a measured concurrency count. Show unavailable
when identity evidence is insufficient, not zero or billing-row count.
There is no initial per-instance drilldown or per-instance chart series.

Exclude all average-hours metrics from iteration one, including
weekday/weekend averages. Do not introduce average-specific denominators or
partial-day inclusion rules. Any later averages require a demonstrated need
and a separate calculation contract. Totals/daily-value partial-coverage
handling, rounding and summary/drawer placement follow the approved contract
below. Usage-pattern inference remains later work.

### Approved iteration-one report contract

This is the intended report contract, not implemented
behavior.

Main table:

- Resource name/type, current size and ODCR prerequisite status.
- Subscription/region context follows the app's shared report conventions.
- Period compute-hours and historical amortized cost, with separate currency
  totals rather than exchange conversion.
- A coverage warning when the target window is incomplete.

Resource drawer:

- Current configuration/parent details and actual covered dates.
- Daily table: date, compute-hours and Historical amortized cost. Uniform
  VMSS/AKS also show distinct billed instances where identity evidence is
  reliable; otherwise that count is unavailable.
- A compact period pricing-mix table: PAYG, RI 1y/3y, SP 1y/3y, Spot and Unknown,
  showing hours, hours percentage and amortized cost by currency under the
  historical-cost contract below. No daily pricing split.
- No averages, per-instance drilldown, concurrency claims or chart required.

Calculation and display:

- Sum unrounded values, then display hours to two decimals and costs with the
  existing currency formatter. Distinct instance counts are integers.
- Preserve the distinction between exact zero and a nonzero amount below the
  display precision. For a positive value below 0.01 at two-decimal precision,
  show `<0.01`; negative residuals must retain their sign and similarly show
  that their magnitude is below the display increment, not become zero.
- Fully covered days without matching usage show zero. Incompletely covered
  days show available observations marked Partial, or Unavailable when none
  exist. Do not present an unqualified zero for an incomplete date.
- Period totals include available observations, with a partial-coverage warning
  when the target window is incomplete. Keep actual covered dates visible.
- Compute pricing-mix percentages from unrounded observed hours and display
  one decimal. Displayed percentages need not sum to exactly 100% after
  rounding; do not silently alter underlying shares to force that total.
  A zero-hours period has no observed percentage mix. Preserve the existing
  unknown-model and invalid/signed-quantity safeguards below.

### First-iteration historical cost contract

Use AmortizedCost snapshots and sum `CostInBillingCurrency` (including MCA
`costInBillingCurrency`) only on matched running-compute records. Label the
result "Historical amortized cost" in both summary and daily detail. Preserve
signed corrections and legitimate pricing fragments. Exclude ODCR supply and
unused financial reservation records as agreed; this is not the whole billing
account's compute/commitment cost.

Preserve the source billing currency (`billingCurrency` in MCA,
`BillingCurrencyCode` in the observed EA schema). Never sum different currencies
into one monetary total; return/display separate currency totals without implicit
exchange conversion. Missing cost/currency or an ActualCost-only snapshot must be
surfaced explicitly, not silently relabeled amortized or treated as zero.

Prepare pricing-strategy inputs in iteration one without implementing scenarios:
return period-level compute-hours, hours percentage and amortized cost by
currency for PAYG, RI 1-year/3-year, SP 1-year/3-year and Spot. Percentages use
matched historical running-compute hours, not billing-row counts or monetary
shares. Preserve absolute hours
and costs, not only percentages. Keep unknown model/term explicit and within the
historical-hours denominator rather than silently treating it as PAYG; a
zero-hours period has no observed percentage mix. Treat Spot as another source
PricingModel and display it as its own historical mix bucket, including its
matched hours/cost in historical totals. Do not hide otherwise in-scope current
resources because they use Spot; their prerequisite status remains explicit.
Spot is still outside ODCR demand for later scenarios. Do not infer historical
pricing model from current priority. Unsupported or inconsistent
quantities/corrections must not become fabricated percentages.

Normalize `PricingModel` and `Term`: observed MCA terms were `1Year`/`3Years`,
EA terms `12`/`36`. Both inspected October Compute populations had populated
terms for RI/SP records and `1 Hour` units throughout; SP 1-year was absent in
these samples, not unsupported. Preserve source model, term, quantity, units,
cost and currency in the projection. Benefit/reservation identity is not needed
to calculate this mix and is not an iteration-one projection requirement.
Return period pricing mix
without daily pricing splits; retain source daily detail for later recomputation.
Display the period mix in the drawer under the approved report contract above.

### Iteration-one evidence projection and runtime interpretation

The deferred builder prepares a business-neutral projection of
Usage Details. Runtime interprets that evidence for this feature; owner
assignments and planning-demand classification are not persisted by the builder.
The approved first schema keeps source-level projected rows without
aggregation or deduplication.

- Builder: select the approved source fields, resolve EA/MCA column aliases and
  normalize dates, numeric types and resource-ID casing. Preserve billing
  evidence and source provenance, not current-inventory joins, ownership
  assignments, eligibility or planning-specific exclusions.
- Runtime: convert original quantities/units to hours with the reusable helper,
  normalize pricing-model/term representations, establish authorized current
  inventory, derive ownership/canonical
  planning identities, match historical usage, apply population and charge rules,
  then calculate daily/period totals and pricing mix. Changing those rules should
  not require rebuilding data unless additional source evidence is needed.
- Minimal content: date/resource identity, quantity/units for hours, amortized
  billing-currency cost/currency, pricing model/term, historical size, usable
  billed-instance identity and specific Tags/AdditionalInfo evidence for charge
  classification and historical joins, including the AKS pool-name tag.
  Subscription/resource group can be derived from ResourceId. Source generation,
  cost basis and covered dates belong in dataset metadata where appropriate.
- Every loaded field must support a named filter, join, displayed value or
  calculation; retain it after transformation only if still needed. Do not add
  benefit/reservation identity or unspecified meter/product/service dimensions
  for hypothetical future consumers. Approved first schema: `Date`, `ResourceId`,
  `Quantity`, `UnitOfMeasure`, `CostInBillingCurrency`, `BillingCurrency`,
  `PricingModel`, `Term`, `ChargeType`, `MeterCategory`, `AdditionalInfo`, `Tags`.
  Keep the original quantity/unit, pricing-model/term values and intact
  Tags/AdditionalInfo for runtime interpretation and troubleshooting. No
  extraction framework is required; unit/term normalization happens at runtime,
  not in the builder.
- Objectively reusable loading/projection/filtering/normalization belongs in the
  loader where useful; ODCR business rules do not. Parsing helpers can remain
  separate rather than forcing arbitrary JSON/tag extraction into its API.
- Do not filter Spot or unknown pricing models out of the projection. Apply the
  agreed exclusions of ODCR supply and unused financial commitments at runtime.
  `ChargeType = Usage` is not an approved exhaustive allowlist that can silently
  drop legitimate corrections. Retain the charge/usage evidence needed to apply
  the eventual exact inclusion predicate. A VM/VMSS ARM type alone is not proof
  of running demand; explicit `ComputeCR` is exclusion evidence, while missing
  `UsageType` is not automatically non-compute. `ComputeHR` is not a mandatory
  field/value on every record. Do not blindly deduplicate monetary fragments.

Use compact multi-subscription Parquet files sized by data volume, not one blob
per resource/subscription. No persisted summaries, complex indexes or additional
serving layers are required for iteration one. Compute list totals in one bounded
batched pass over the selected projected period rather than per-resource reads;
avoid needlessly repeating downloads/processing for a drawer. Broad-access users
must work well too: validate a large synthetic all-access population, not just
a subscription-pruned demo. Measure
cold-load latency, bytes downloaded, blob requests and peak memory against a
response-time target selected before declaring readiness. Optimize measured
bottlenecks after the complete Cost Details-to-screen slice works.
See the [deferred builder and loader](#deferred-builder-and-loader) contract.

### Deferred builder and loader

This is future design, not acquisition behavior.

- Keep the builder as an independent Data Collection pipeline, scheduled every
  five minutes through the existing dispatcher. Acquisition does not invoke it.
  The builder joins the existing optional shared exclusive operation gate;
  unrelated collectors are not migrated to that gate.
- Once admitted, compare the complete committed source/month set, including
  removals, transformation/schema version and output existence with the last
  successful build. Unchanged inputs with valid output mean No work. Empty
  input with old output requires clearing it; missing output with available
  input requires rebuilding. Failed reads are errors, never authoritative
  deletions. No pre-launch dependency graph or change-detection hook is required.
- Read only committed snapshots, including older retained snapshots for failed
  sources. Rebuild changed contributions in bounded batches; reuse unchanged
  finalized contributions. Pin input generations and respect readers during
  retirement. Serialization with acquisition does not by itself protect readers.
- Publish one consolidated business-neutral Parquet generation atomically with
  exact input provenance, coverage and schema/transformation versions. Preserve
  the old derived generation on failure. Report coverage follows the derived
  generation actually served, not newer acquisition metadata.
- Source/full acquisition flush and retention only change authoritative inputs.
  The next successful build reconciles removals, including empty input; no
  cascading deletion or builder invocation occurs. Previously published reports
  can remain until reconciliation succeeds. Builder disablement, contention or
  failures can extend that interval.
- Builder-only flush clears its output and processed-input state, not upstream
  snapshots or enablement. The next build reconciles the latest committed set;
  it does not replay historical flush events or resurrect removed contributions.
- Use one projected Blob Parquet dataset and minimal manifests, without
  persisted summaries, additional serving stores or complex indexes. Validate
  the full acquisition-to-screen flow and broad-access workloads before adding
  such optimizations. Keep memory bounded and avoid per-subscription/resource
  blob fan-out or repeated full raw-data scans.
- Preserve `float64` analytical costs/quantities, signed corrections and tiny
  residuals without display rounding. Keep currencies separate and use stable
  bounded sums with explicit reconciliation tolerances. Reject non-finite
  values and distinguish missing from zero. Exact decimal arithmetic, if later
  required, must start at acquisition rather than casting stored floats.
- Runtime normalization handles term aliases such as `12`/`36`, `1Year`/`3Years`
  and `P1Y`/`P3Y`; unknown units/terms remain explicit. The projection preserves
  original evidence rather than assigning ownership or eligibility.

### Later estimation monetary assumptions

Iteration two will define target strategies for keeping the historical pricing
mix, 100% RI and 100% SP, including terms, rates, defaults and overrides. Full
RI/SP scenarios may be more beneficial than the observed mix; that is a scenario
comparison, not a guaranteed saving or an acquisition recommendation.
"Keep historical mix" explicitly applies observed hours proportions as a
modeling assumption. It does not assert spare RI/SP benefit availability for
additional unused ODCR hours or guarantee historical rates for the current
representative size. Benefit scope, matching and rate selection remain to be
specified in iteration two, not inferred from historical percentages.
Baseline/percentile quantity choices were discussed, but measured concurrency
percentiles require richer timing evidence. The exact recommendation, pricing
and override rules remain to be designed.

Do not equate historical blended rates with guaranteed future prices.
Incremental cost depends on held but unused capacity, matched existing ODCR,
competing consumers, negotiated rates and RI/SP availability/reallocation.
Neither RI nor SP is a physical-capacity guarantee. Unresolved size/zone,
pricing or eligibility evidence must not produce a precise-looking estimate.

## Optional timing enrichment: value versus effort

| Source | Added value | Main limitation / effort |
| --- | --- | --- |
| Cost Details only | Per-instance hours/cost, historical ownership, sizing bounds | No exact overlap; recommended initial scope |
| VMSS availability metrics | Observed overlap and concurrency profile | Availability is not allocation; reconcile provisioning, zero values and missing samples |
| Activity Logs | Capacity changes, lifecycle and maintenance context | Incomplete event/state reconstruction; writes are not necessarily creates |
| Both enrichments | Stronger explanation and timing evidence | Highest collection and reconciliation complexity |

Minute-level `VmAvailabilityMetric` split by `VMName` can establish observed
overlap; Activity Logs add capacity-change and maintenance context without
proving the cause of a surge. Availability samples do not necessarily begin
at creation and cannot replace billed duration.

No automatic collection of all VMSS metrics or all lifecycle logs is agreed.
Proposed follow-up: enrich selected high-impact resources only when the
uncertainty range changes the reservation decision. Defer event-based lifecycle
reconstruction and maintenance-surge exclusions from the initial simulator.

## Acquisition dependency

The [implemented acquisition contract](cost-details-collection.md) owns
billing-source settings, fixed AmortizedCost, retention/calendar finalization,
bounded transfer/conversion, publication, lifecycle and progress. It preserves
all source rows/columns without application-subscription filtering or billing
lag. Existing Usage collectors are unchanged.

The report depends on committed acquisition snapshots; it does not treat the
builder, loader or report as already implemented. Consumer authorization and
business interpretation remain server-side read responsibilities.

## Resolved reporting decisions

All three decisions below are resolved and supplement the collector readiness
and report-calculation requirements. They are not pending acquisition decisions.

### Eligibility and first-iteration visibility

Retain otherwise in-scope resources with Failed or
Unknown prerequisites, with explicit prerequisite status. Include their matched
historical hours/cost in historical totals under the agreed usage/cost rules.
Keep managed-owner/product exclusions unchanged.

Visibility and historical consumption do not imply technical eligibility.
Eligibility for later automatic reservation scenarios remains a separate
estimation decision, not a reason to hide these resources in iteration one.

### Reporting window across billing sources

Use one shared 30-calendar-day target window, ending
at the earlier of the newest committed coverage date across participating
billing sources and today minus the consumer's configured billing lag.
An older source does not hold back the report.

Participating sources are enabled sources plus sources with retained billing
data, not merely discovered sources. A disabled source remains included until
its retained data is flushed or expires; disabling alone must not make a report
appear complete. Enabled sources without committed data still participate.

- Request billing data through today and refresh open periods daily without
  applying billing lag during acquisition. Consumers apply their own lag.
- Only committed snapshots advance coverage. A running or failed refresh leaves
  the previous committed snapshot usable. Commitment proves successful pipeline
  processing, not that Azure has finished reporting all charges for that day.
- Display actual covered dates and unavailable intervals per source and for the
  report. A date is complete only when all participating sources cover it,
  independently of resources. Absent matching resource/day usage is zero within
  complete coverage. If a source lacks coverage, observed cross-source totals
  are potentially incomplete, not proof of zero usage for any particular resource.
- Keep current resources visible. Label report history and totals potentially
  incomplete when any participating source lacks coverage within the target window;
  do not infer which resources are unaffected. A source with no committed
  snapshot shows history unavailable; if none has a snapshot, no historical
  reporting window can be populated.
- Use observed hours for pricing mix, exposing observation duration and partial
  coverage. No average-hours metrics are supplied in iteration one. Do not silently present
  unequal histories as complete, directly comparable 30-day observations.
  Apply the approved report contract's partial-coverage presentation.

### Partial failure and publication across billing sources

Publish successful billing sources independently.
A failed source retains its previous committed snapshot, or remains unavailable
if it has none. A failure must not block publication for healthy sources.

- Publish each acquisition source update atomically; never expose a half-built
  source snapshot. Business-neutral projected Parquet is built separately and publishes
  as one consolidated generation, without a separate persisted summary dataset
  in iteration one. Report totals/mix are calculated on read; acquisition and
  derived publication are separate. Preserve exact input
  provenance and previous committed data on failure; report coverage follows
  the derived generation actually served. See the
  [deferred builder contract](#deferred-builder-and-loader).
- Show per-source progress/failures and partial-success run status. Subsequent
  normal refreshes retry failed work and retain already committed data; finalized
  unchanged months are skipped. There is no source-specific refresh API in this
  acquisition slice, and open months remain eligible for normal refresh.
- Assess completeness per date across participating sources, independently of
  resources, using committed coverage rather than the latest run's success.
  A failed refresh need not make already-covered dates incomplete.
- Preserve source provenance on usage rows and combine legitimate resource/day
  records across sources. A resource's history may span several billing accounts
  or profiles; do not assign it permanently to one source or infer membership
  from observed rows, missing rows or current inventory.
- Do not collect or maintain historical billing-source membership or transfer
  evidence for resources/subscriptions. This is an agreed simplification, not a
  deferred collector for future iterations. It does not remove historical AKS
  ownership evidence needed for resource aggregation.
- Completeness is relative to the participating source set, not proof that no
  charges exist in an unconfigured former account. Missing coverage from any
  participating source makes observed report totals potentially incomplete;
  retain available data without guessing per-resource completeness.

## Remaining work and release gates

Before the first inventory/quantity/cost/daily-detail iteration:

Apply the resolved visibility, reporting-window and independent-publication
[reporting decisions above](#resolved-reporting-decisions)
when implementing the population, coverage and publication contracts.

1. Implement the four query families, exclusions, canonical identities and
   Flexible-instance presentation; reconcile with shared Coverage classification
   rather than maintaining contradictory ownership rules. Coverage UI changes
   are not already authorized or implemented by this record.
2. Implement the agreed unique subscription/node-RG/pool-name historical join,
   accepting same-name logical continuity; reject ambiguous mappings and omit
   unmatched historical targets. Record provenance without implying proven
   incarnation continuity. Disclose the accepted managed-owner classification
   limitation; further ownership discovery is not an iteration-one prerequisite.
3. Verify and reuse Coverage's scope/authorization mechanism for server-side
   inventory-to-billing joins, including historical child detail and scope
   changes. Handle ARM-ID reuse as the separately documented identity limitation.
4. Reuse/adapt the unit-conversion helper and validate EA/MCA physical-hours
   semantics, monetary basis/currency, legitimate billing fragments and
   corrections. Trust committed covered dates and zero-fill absent matching
   records; no per-resource completeness/lifecycle inference is required.
5. Implement the approved supplied/displayed metrics and calculation rules in
   the report contract above. Baseline is period compute-hours
   and historical amortized cost, with daily hours/cost in the drawer and no
   initial per-instance drilldown. Include the agreed daily table, supporting
   distinct billed instance counts where available; all average-hours metrics
   are outside iteration one. Apply the agreed units, historical-cost/mix
   formulas, partial-coverage and zero-day handling, rounding, currency grouping
   and summary/drawer placement. Use normalized source billing dates for daily
   facts; do not infer intraday timing from daily records.
   Show zero-usage days within complete committed coverage; do not introduce
   average denominators or later creation-adjusted projection rules. Aggregate
   instance-hours may exceed 24 per day and are not concurrency or per-VM uptime.
   Do not copy the original script's active-day-only denominator, 24-hour
   aggregate clamp or ephemeral heuristic. Unused-capacity cost remains deferred.
   Implement the agreed rolling 30-day history; present current configuration and
   representative modeling size separately from source historical size/zone
   evidence.
6. Implement the deferred builder and loader against the existing committed
   acquisition contract, including bounded reads and generation retention/pinning.
   Validate the end-to-end cost-to-screen flow and refine UI/UX iteratively
   before designing persisted summaries or additional serving layers; see the
   [builder and loader contract](#deferred-builder-and-loader).
   Keep later ODCR Usage reuse/parity outside the first-slice projection scope;
   do not broaden its columns or replace existing Usage collectors for that goal.
   Acquisition alone is not a report backend.
7. Benchmark builder/loader throughput and validate Azure-hosted execution,
   deployment permissions, SAS lifetime, concurrency/memory and manifest scaling.
   Validate all-access list/drawer performance with a large synthetic population.
   Do not rely on subscription pruning or
   introduce thousands of subscription-sized blob downloads. Freeze the exact
   runtime charge predicate using the approved first projection, and select a measurable
   response-time target; no speculative indexes or persisted summaries are
   prerequisites to the first complete vertical slice.

Before a later sizing/pricing increment: specify compatible sizing buckets,
existing ODCR/competing-consumer treatment, defaults and Coverage-decision
behavior, holding periods, RI/SP assumptions and uncertainty presentation.
Collect/verify planning-resource creation evidence and define creation-aware
observation windows, boundary-day handling and insufficient-history
guardrails. Lookback configurability and minimum age/history thresholds remain
parked options, not first-iteration prerequisites or selected defaults.
Metrics/Activity Logs, Flexible-parent history reconstruction, ASR targets and
deleted-resource browsing are outside the first iteration.

## References

- [Current Coverage resources and evidence](odcr-coverage-resource-types.md)
- [Current Coverage decisions](odcr-coverage-decisions.md)
- [Current Usage report](odcr-usage-views.md)
- [Cost Details acquisition contract](cost-details-collection.md)
- [ODCR support and limitations](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-overview)
- [AKS CRG integration](https://learn.microsoft.com/en-us/azure/aks/use-capacity-reservation-groups)
- [ARG supported tables and types](https://learn.microsoft.com/en-us/azure/governance/resource-graph/reference/supported-tables-resources)
- [Databricks managed resource-group property](https://learn.microsoft.com/en-us/azure/templates/microsoft.databricks/2024-09-01-preview/workspaces)
- [Flexible VMSS capacity-reservation association](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-associate-virtual-machine-scale-set-flex)
- [Attach/detach Flexible VMSS members](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/virtual-machine-scale-sets-attach-detach-vm)
- [VMSS upgrade policies](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/virtual-machine-scale-sets-upgrade-policy)
- [Capacity reservation overallocation](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-overallocate)
