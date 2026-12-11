# ODCR capacity planning (design record)

## Status and purpose

Design discussion recorded on 2026-12-11. This is not an implemented report or
a fully approved implementation specification. Agreed scope, observed evidence,
proposals and unresolved questions are distinguished below.

The local `preview/cost-details-collection` branch contains a shared billing
collector prototype, described in
[Cost Details collection](cost-details-collection.md). It does not yet implement
the inventory, classification, sizing or pricing experience described here.
Current Coverage and Usage contracts remain unchanged.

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

Start with an inventory table before a sophisticated optimizer:

1. List supported current resources, their workload classification and ownership
   evidence, eligibility, recorded period quantity and cost.
2. Keep current resources without usage visible. Missing usage is not zero cost
   or proof of inactivity.
3. Open daily usage detail on selection; distinguish individual VMs from
   aggregate resources.
4. Add quantity/pricing scenarios and recommended defaults incrementally.

Reusing [Coverage decisions](odcr-coverage-decisions.md) is proposed: resources
marked `not_required` remain understandable in inventory but need not have an
automatic reservation scenario. The exact default treatment of unmarked
resources and manual overrides is still open.

## Agreed population and identity

Current Azure inventory is the default population, not historical billing.

| Workload | Planning unit |
| --- | --- |
| Customer-managed standalone VM | Individual VM |
| Flexible VMSS member | Individual VM, retaining its parent relationship |
| AVD session-host VM | Individual VM, retaining its host-pool relationship |
| Standalone Uniform VMSS | Scale set |
| Standard VMSS-backed AKS node pool | Node pool, linked to its backing VMSS models |

Reuse the [canonical Coverage identities](odcr-coverage-resource-types.md):
normalized VM ID, standalone Uniform VMSS ID, or
`{clusterId}/agentPools/{poolName}`. AVD and Flexible membership annotate VM
rows, not additional rows. AKS backing VMSS and instances must not double count
their canonical pool. No new AKS-specific sizing source or pool-option analysis
is proposed. ASR targets are outside first scope.

An optional toggle includes historical resources not found in current inventory.
The user-facing intent is "include deleted", but absence alone does not establish
deletion: scope, permissions, stale/incomplete inventory and ownership uncertainty
must remain explicit. Historical data must not fabricate a current actionable
resource or receive historical ownership from a current mapping without evidence.

Known unsupported managed compute is excluded from sizing and estimate totals.
Proposed notice:

> Supports eligible standalone VMs, Flexible VMSS member VMs, Uniform VMSS,
> AKS node pools and AVD session-host VMs. Other managed compute, including
> Databricks, Azure Batch, Azure Machine Learning, Managed DevOps Pools and
> Azure Data Explorer, is excluded from sizing and estimates.

Disclose that these totals are not the complete VM-compute bill. Managed-service
CRG support not found in public documentation is an unverified integration,
not proof that support is technically impossible. Per-resource prerequisites
still apply, including supported SKU, deployment/placement restrictions and
exclusion of Spot. An ARM Compute type alone is insufficient for inclusion.

## Ownership must work without billing

Maintain separate dimensions for ARM type, workload ownership, technical
eligibility, business coverage decision, historical demand and pricing.
Classification requires provenance and uncertainty, not generated-name guesses.

### AVD

ARG `DesktopVirtualizationResources` exposes
`microsoft.desktopvirtualization/hostpools/sessionhosts`.

- `properties.resourceId` links to the Compute VM.
- `properties.virtualMachineId` links to the VM incarnation GUID.
- The session-host ARM ID identifies its parent host pool.

Join the VM ID to `Resources` for configuration and compare the GUID with
`properties.vmId` to detect stale registrations. All 20 visible registrations
in a live probe matched both the VM ARM ID and incarnation GUID. This is sample
validation, not a guarantee of complete visibility across tenants/scopes.

Historical billing can identify AVD through `AdditionalInfo.EmittingService =
WVD`. A valid `cm-resource-parent` host-pool tag is additional ownership evidence.
The marker is not present on every charge row: in one monthly sample, 160
identified VMs had 5,863 marked rows and 86 unmarked rows, including rows before
their first observed marker. Do not propagate classification arbitrarily
backward in time. Windows Client BYOL and VM naming are not authoritative.

### Databricks and other managed Compute resources

For live Databricks classification, join workspace
`properties.managedResourceGroupId` to the VM/VMSS resource group. The resource
group's `managedBy` can provide the reverse owner link. Use normalized exact IDs,
not a `databricks-*` resource-group naming convention.

Both visible workspaces in a live probe had matching forward/reverse ownership
links. No active Databricks VM population was available to validate the complete
join end-to-end. VM-level `managedBy` alone is insufficient: all 2,146 VMs in
that probe had it empty, including two VMs in managed-application resource groups.

Inspect explicit service ownership and recognized tags before including ordinary
Compute resources. Do not exclude all managed groups indiscriminately: AKS has a
supported CRG integration. Publisher-managed applications and other unresolved
managed ownership need review rather than automatic support classification.
Exhaustive detection of services materializing Compute resources remains open.
Missing owner visibility is not proof of customer management.

## Billing evidence observed

Read-only inspection covered one MCA day and full month, plus two EA monthly
reports. Customer identifiers and raw records are intentionally not copied here.
These are observed examples, not mandatory fields guaranteed on every record.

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

Databricks records in one EA month exposed ownership through tags while
`AdditionalInfo.VMName` and `VMProperties` were null. Cluster membership and
instance-pool membership are not interchangeable. An explicit historical cluster
tag is stronger than guessing a cluster from its VM name.

Billing rows are not instance counts. A single VM can have several rows across
RI/SP/on-demand benefits. One observed instance's 7 + 13 + 4 hours reconciled
to 24 hours. Deduplicate identity and aggregate legitimate compute charge
segments; do not blindly deduplicate identical-looking monetary rows.

Validate EA/MCA schema aliases, charge type, units, benefit normalization,
adjustments and resource incarnation handling before treating quantity as
physical instance-hours. Separate ComputeHR, ComputeCR, unused financial
commitments and non-compute charges. Zone evidence may be unavailable.

## Cost-Details-only sizing model

Recommended first approach: billing-derived estimates with uncertainty ranges,
not reconstructed exact concurrency.

### Individual VM

For one dedicated reserved slot held over a complete period, unused hours are
holding-period hours minus compatible billed compute-hours. For example, 720
held hours and 400 compatible VM-hours imply 320 unused reservation-hours.
Include fully inactive days, not only days with usage. Treat missing data as
unknown and split resizes into compatible configurations.

Sharing fewer reserved slots across several standalone VMs reintroduces the
same overlap uncertainty as VMSS.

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

### Monetary assumptions

Proposed user choices are historical pricing mix, 100% RI or 100% SP, with
defaults that can be overridden. Baseline/percentile quantity choices were
discussed, but measured concurrency percentiles require richer timing evidence.
The exact recommendation, pricing and override rules remain to be designed.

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

A live VMSS probe illustrated the trade-off:

- Billing showed two 24-hour instances and two approximately 11/13-minute VMs.
- One-minute `VmAvailabilityMetric`, split by `VMName`, confirmed overlap and a
  peak of four; each short-lived instance had only nine non-null metric buckets.
- Activity Logs exposed desired capacity changing from 2 to 4, plus
  upgrade/reimage operations and instance deallocation evidence. This strongly
  suggested temporary maintenance surge, without proving the workflow's cause.
- One instance's logged creation preceded its first availability sample by
  several minutes. Availability alone would undercount billed duration.

No automatic collection of all VMSS metrics or all lifecycle logs is agreed.
Proposed follow-up: enrich selected high-impact resources only when the
uncertainty range changes the reservation decision. Defer event-based lifecycle
reconstruction and maintenance-surge exclusions from the initial simulator.

## Collection decisions and implementation gaps

- Shared monthly acquisition and Parquet shards are a prototype, not a separate
  download per consumer. Existing VM/CR collectors are not migrated.
- Intended acquisition is billing-level only: EA account or MCA profile, with
  app subscription filtering after download. The prototype still inherits
  per-subscription mode; this must change before adopting the intended design.
- Refresh mutable month snapshots through a configurable finalization day;
  passing the date without a successful final refresh must not freeze data.
- Initial implementation uses AmortizedCost. Do not assume one basis or every
  schema yields directly usable physical hours without validation.
- Keep bounded Durable transfers and conversion; no complete local CSV staging.
  An 80 MiB transfer benchmark was proposed; the prototype remains at 8 MiB.
- Preparing reports has no known percentage. Byte-based download/conversion
  progress is proposed; current parent status is only coarse scope/month progress.
- A future export-source adapter can bypass acquisition and reuse published shards.

## Open decisions before implementation

1. Complete live ownership exclusions and define unresolved-ownership UX.
2. Define historical identity/mapping confidence and scope/permission behavior.
3. Validate normalized physical-hours semantics and correction handling.
4. Specify compatible sizing buckets, existing reservation interaction and pricing.
5. Select default quantities/strategies and Coverage-decision behavior.
6. Define history/holding periods, zero-usage and incomplete-period treatment.
7. Benchmark transfer sizes and validate Azure Durable execution, deployment
   permissions, SAS lifetime, concurrency/memory and shard-manifest scaling.

## References

- [Current Coverage resources and evidence](odcr-coverage-resource-types.md)
- [Current Coverage decisions](odcr-coverage-decisions.md)
- [Current Usage report](odcr-usage-views.md)
- [Preview collection contract](cost-details-collection.md)
- [ODCR support and limitations](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-overview)
- [AKS CRG integration](https://learn.microsoft.com/en-us/azure/aks/use-capacity-reservation-groups)
- [ARG supported tables and types](https://learn.microsoft.com/en-us/azure/governance/resource-graph/reference/supported-tables-resources)
- [Databricks managed resource-group property](https://learn.microsoft.com/en-us/azure/templates/microsoft.databricks/2024-09-01-preview/workspaces)
