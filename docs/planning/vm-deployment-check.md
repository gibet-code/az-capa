# Check if VMs can be deployed, and suggest alternatives

**Status:** Draft. Nothing below is implemented.

**Issues:** [#56](https://github.com/gibet-code/az-capa/issues/56), [#57](https://github.com/gibet-code/az-capa/issues/57) for retiring sizes, and [#27](https://github.com/gibet-code/az-capa/issues/27) for size suggestions

## Need

A VM can't start, its size will be retired, or a new workload must be placed. In each case, users
need to know what blocks it and what would work instead.

## What the user gives

| Input | Notes |
| --- | --- |
| One or several existing VMs, scale sets or AKS pools | Their properties are read from Azure |
| A list of sizes with quantities, a subscription, a region and maybe a zone | |
| Properties: vCPUs, memory, disks and others | Sizes are found first, with [the size recommendation](https://github.com/gibet-code/az-capa/issues/27) |

## 1. What blocks a size

Check in this order. A real lack of capacity is known only after a failed attempt.

| Check | Result when it fails |
| --- | --- |
| Offered in the region | Not offered here |
| Offered in the zone. Compare physical zones, because each subscription numbers its zones differently | Not offered in this zone |
| Not retired | Retired, or retiring on a date |
| Not restricted for the subscription, in the region and in the zone | Restricted: request access |
| Enough quota | Request quota, with the missing number |

**Quota**

- Three limits count: the VM family, the total of the region and the number of VMs.
- Add up everything the user asks for: two sizes of the same family share one limit.
- Stopped VMs already use their quota. Restarting one needs no more.
- A resize inside the same family needs only the difference. Another family needs the full amount.
- Capacity reservations use quota too.
- When a size is restricted everywhere and quota is missing, say to request access first: a quota
  request alone would probably be refused.

## 2. Which other sizes fit

For an existing resource, a size must pass all these checks:

| Property | Rule |
| --- | --- |
| vCPUs and memory | At least the same. Use the vCPUs really available, for sizes with fewer active cores |
| Data disks and network cards | At least the number used today |
| Disk operations and throughput of the VM | At least the same, when known |
| Premium storage | Required |
| Accelerated networking, hibernation, Ultra Disk | Required only when enabled today. Ultra Disk depends on the zone |
| Zone | Same physical zone. A scale set needs all its zones |
| Processor type | Arm sizes never replace Intel or AMD ones |

The user can relax four rules. By default, nothing changes:

| Choice | Default | If relaxed |
| --- | --- | --- |
| Temporary disk | Keep it | A Linux VM can be resized. A Windows VM must be recreated |
| VM generation | Keep it | Generation 1 to 2 needs a preparation of the VM, never the reverse |
| Disk controller | Keep it | SCSI to NVMe needs a compatible system |
| Processor vendor | Keep it | Intel to AMD, or the reverse |

**Missing information never means compatible.** Show the size as "to check", with the reason.

## 3. What is suggested

- The cheapest size of each family, so that the list stays short. Prices come from
  [VM prices](../specs/vm-prices.md).
- Each suggestion gives its quota, zones, restrictions, price difference and what must change.
- Three separate groups, because the effort is different: another size in the same place, another
  zone, another region. The last two mean recreating an existing VM.
- When nothing fits, show which check removed the most sizes.

Azure Advisor can suggest a smaller size from real use. It could replace the vCPU and memory of the
current size, never the other rules.

## Retiring sizes

- The list covers VMs, Uniform scale sets and AKS pools. For a pool, the change is made on the pool,
  not on its scale set.
- Azure gives the retirement date of some sizes only. The others come from a list in
  [compute_skus.py](../../services/compute_skus.py), which must be kept up to date.
- Specialized families, such as GPU or memory-optimized ones, may have no close replacement. Say so
  instead of suggesting a weak match.

## Not covered

Always tell the user what was not checked:

- capacity at this moment;
- the space and data of the temporary disk;
- whether the system and its drivers support another generation or controller;
- network bandwidth and the real load of the VM;
- Azure Policy, proximity placement groups and dedicated hosts.

A running VM restarts during a resize. It must sometimes be stopped first, and so must the other VMs
of its availability set.

## Open questions

- Which input comes first?
- Is quota collected earlier recent enough, or is it read again for each check?
- Are target families chosen by rules, or by a list to maintain?
- Is a lack of capacity shown from past failures in Allocation Events?
- Can a check be saved, shared or exported?

## Before building

These rules come from two earlier scripts. Test them on VMs with Ultra Disk or hibernation, and on
scale sets with data disks: these cases were never tried on real resources.
