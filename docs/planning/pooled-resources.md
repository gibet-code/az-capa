# More pooled resources

**Status:** Draft. Nothing below is implemented.

**Issue:** [#20](https://github.com/gibet-code/az-capa/issues/20)

## Need

Some services run on groups of VMs that come and go. The app understands two of them:
Uniform scale sets and AKS pools based on scale sets. For the others, either the VMs are
missing, or each VM is handled alone. A VM that is often recreated has too little history,
so [plans](../specs/odcr-capacity-reservation-plans.md) understate what the pool needs.

## Candidates

| Pool | Today | What we know |
| --- | --- | --- |
| Azure Virtual Desktop (AVD) host pools | Each VM alone | |
| Databricks | Each current VM alone | VMs are constantly recreated |
| Flexible scale sets | Each VM alone | See [below](#flexible-scale-sets) |
| AKS pools without scale sets, and node autoprovisioning | Not in Coverage | |
| Machine Learning, Managed DevOps Pools, Data Explorer | Not studied | Only their billing markers are known |

## Questions for each type

Answer them in this order. The first one can end the study of a type.

1. **Do its VMs support capacity reservations?** Who can set the reservation group, when
   Azure or another service manages the VMs?
2. **How is it found in Resource Graph?** The pool, its current VMs and the link between
   them. Names are never guessed.
3. **What is its stable ID?** It must work for an empty pool, and for
   [decisions](../specs/odcr-coverage-decisions.md).
4. **How is it found in billing data?** For VMs that no longer exist, too.
5. **How do we get detail finer than a day?** See [below](#finer-detail-than-a-day).
6. **Can a pool have several VM sizes?** A plan has one line for each size.

## Shared rules

- A VM belongs to one row only. AVD and Databricks VMs are separate rows today, and some have
  decisions. Choose what happens to these rows and decisions.
- Count the 14 observed days for the pool, not for each VM.
- Existing [prerequisites](../specs/odcr-coverage-resource-types.md#configuration-prerequisites)
  may not apply, and a type that can't use reservations needs its own check.
- Things to adapt: Coverage rows, filters, capacity backing and export; plan matching, zones
  and exclusions; the demo data.

## Identifying a pool in billing data

These markers were seen in Cost Details. Those of managed services must be checked again
before use.

| Service | Fields |
| --- | --- |
| VMSS | `AdditionalInfo.VMName`, `VMSSName`, `ServiceType`, `UsageType = ComputeHR` |
| Databricks | `Vendor = Databricks`; cluster and instance-pool tags |
| AVD | `EmittingService = WVD`, not present on all rows; `cm-resource-parent` tag |
| Machine Learning | `ClusterType`, `EmittingService` |
| Managed DevOps Pools | `EmittingService = CloudTest` |
| Data Explorer | `EmittingService = Azure Data Explorer` |

## Finer detail than a day

Billing gives hours per VM and day, not when they ran. Plans use `VmAvailabilityMetric` for
this, on VMs and scale sets only.

| Source | What it adds | Limit |
| --- | --- | --- |
| Billing data | Hours and cost per instance, including deleted ones | No exact overlap |
| VM metrics | Number of instances over time | One series per VM: many requests for a pool whose VMs change often. Very short-lived VMs can give more hours than billed |
| Metrics or logs of the service itself | Maybe the size of the pool, in one request | To study for each type |
| Activity Log | Starts and stops | Incomplete: a write is not always a creation |

The regional metrics API still returns data for deleted scale sets, for up to 93 days. Check
that it does the same for deleted VMs.

## Flexible scale sets

- Members can be billed without their scale set, so billing can't tell who was a member in
  the past. Creation profiles, names and dates are not enough either.
- A row for the whole set must replace its member rows, not add to them.
- Members still need their own reservation group, and a compatible size and zone.

## Replaced AKS pools

A pool deleted from a cluster that still exists has history that no current pool uses. It
could be shown, and added to a current pool only when the user chooses it:

- Match it by subscription and node resource group. Similar names prove nothing.
- Call it "historical only", not "deleted".
- Never count the same hours twice. Two pools running together during a replacement are real
  demand.
