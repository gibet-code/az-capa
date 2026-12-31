# Check if VMs can be deployed, and suggest alternatives

**Status:** Draft. Nothing below is implemented.

**Issues:** [#56](https://github.com/gibet-code/az-capa/issues/56), [#57](https://github.com/gibet-code/az-capa/issues/57) for retiring sizes, [#59](https://github.com/gibet-code/az-capa/issues/59) for recent
attempts, and [#27](https://github.com/gibet-code/az-capa/issues/27) for size suggestions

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

Check in this order. These are facts: each one is true or false. The chance of getting capacity is
[separate](#2-what-are-the-chances-of-getting-capacity).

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

## 2. What are the chances of getting capacity

Past attempts are the only source for now, and none is certain. Show both kinds side by side, with
their date, and never as one single score.

| Source | What it says | Limits |
| --- | --- | --- |
| Attempts on the selected resources | What happened, when, and the error | Only existing resources |
| Recent attempts of the whole organization | Successes and failures for a size, a region and a zone | Past only. Few attempts prove nothing |

### Attempts on the selected resources

- Read with the user's access, like [Allocation Events](../specs/allocation-events.md) today.
- Show the last attempts, with the reason of each failure.
- Collected data stops at the start of the current day. For a VM that has just failed, read its
  Activity Log directly from Azure.

### Recent attempts of the whole organization

This shows tendencies that one user can't see, such as "this size has failed in zone 2 since
yesterday, but works in zone 1". It uses everything collected by the app, not only what the user can
see. So it follows strict rules:

- Only totals for a size, a region, a physical zone and a period.
- Never a name, an ID, a subscription, an error message or an exact time.
- With too few attempts, show only "not enough attempts". Otherwise, a user could guess what another
  team did.
- An administrator can turn it off.

Today, a user only gets data about resources they can see. This is an exception to that rule, so it
must be decided explicitly and written in the
[authorization specification](../specs/authorization.md).

**What counts**

- Successes: VMs created, started, or moved to another host.
- Failures: only a real lack of capacity. Restrictions, quota and policy errors are shown apart.
- An automatic retry can repeat the same failure many times. Count it once for each VM and hour.
- Say "3 of 4 attempts failed", never only a percentage.
- One small VM that starts doesn't prove that 50 large ones will.

**What is missing today**

| Missing | Consequence |
| --- | --- |
| Size and zone of a start or a restart | Must be found in the configuration of the VM at that time. Its current size can be different |
| Size and zone of a failed creation | Azure doesn't give them in the event. Unknown is better than a guess |
| Scale sets | Not collected |
| Collection when Allocation Events is turned off | No data |

This is close to the allocation history of
[Activity Log Materializers](activity-log-materializers.md#allocation-history), and depends on the
[rework of the collector](activity-log-collector.md).

## 3. What the user needs

This part needs its own design, with mock-ups tested by users. The first scripts had a few yes/no
options, because a spreadsheet needs to stay simple. The app can do much better.

### One list of needs

Each need has a value and an importance:

| Importance | Effect |
| --- | --- |
| Required | Sizes that don't match are removed |
| Preferred | Sizes that match come first |
| Not important | Ignored, but the difference is shown |

For an existing VM, the list is filled with what it uses today. For a new one, the user starts from
an empty list or a model.

| Group | Needs |
| --- | --- |
| Compute | vCPUs, memory, memory for each vCPU, vCPUs for each core, fewer active cores for licenses |
| Processor | Vendor, type (x64 or Arm), age of the family, GPU type and number |
| Disks | Number, operations and throughput, premium storage, Ultra Disk, disk controller |
| Temporary disk | Present or not, size, system disk stored on it |
| Network | Number of cards, accelerated networking, bandwidth |
| Security and features | VM generation, trusted launch, confidential computing, encryption at host, hibernation |
| Place | Regions, zones, same zone for all or spread |
| Cost and life | Maximum price, Reserved Instance or savings plan sold, capacity reservations supported, no retirement before a date |

vCPUs and memory accept a range, such as "between 8 and 16" or "up to 20% less". Azure Advisor can
propose lower values from real use.

### Help the user decide

- **Show what each need costs:** "Accept AMD: 12 more sizes. Accept no temporary disk: 7 more". This
  is the most useful help when nothing fits.
- **Start from a goal:** same as today, easiest change, lowest price, or best chance of getting
  capacity. The user can then change any need.
- **Show the effort, don't hide the size:**

| Effort | Example |
| --- | --- |
| Resize | Same generation, disk controller and kind of temporary disk |
| Prepare, then resize | Generation 1 to 2, or SCSI to NVMe |
| Recreate | Windows VM that gains or loses its temporary disk, other zone, other region, Arm |

- **Missing information never means compatible.** Show the size as "to check", with the reason.
- **Several resources:** group those with the same needs, and allow one answer for each group.

### Rules for an existing resource

These defaults come from the first scripts:

- At least the same vCPUs, memory, disk operations and throughput. Use the vCPUs really available,
  for sizes with fewer active cores.
- At least the number of data disks and network cards used today.
- Accelerated networking, hibernation and Ultra Disk are required only when enabled today. Ultra
  Disk depends on the zone.
- Same physical zone. A scale set needs all its zones.
- Same generation, disk controller, temporary disk and processor vendor.

## 4. What is suggested

- The cheapest size of each family, so that the list stays short. Prices come from
  [VM prices](../specs/vm-prices.md).
- Each suggestion gives its quota, zones, restrictions, price difference, effort and chances of
  getting capacity.
- The user chooses the order: effort, price or chances.
- Three separate groups, because the effort is different: another size in the same place, another
  zone, another region. The last two mean recreating an existing VM.
- When nothing fits, show which check removed the most sizes.

## Retiring sizes

- The list covers VMs, Uniform scale sets and AKS pools. For a pool, the change is made on the pool,
  not on its scale set.
- Azure gives the retirement date of some sizes only. The others come from a list in
  [compute_skus.py](../../services/compute_skus.py), which must be kept up to date.
- Specialized families, such as GPU or memory-optimized ones, may have no close replacement. Say so
  instead of suggesting a weak match.

## Not covered

Always tell the user what was not checked:

- whether Azure will really have the capacity;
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
- Which needs are in the first version? All of them would be too many to show at once.
- Can a set of needs be saved as a model for a team?
- How many attempts are enough to show a tendency, and over which periods?
- Is the exception for organization totals acceptable everywhere? Is it on by default?
- Are totals limited to the scope of the app, or also to the locations it covers?
- Can a check be saved, shared or exported?

## Later: Azure's placement score

Not part of this design for now. Azure can estimate the chance of getting regular VMs, but Microsoft
must approve access for each subscription. Come back to it if access becomes more widely available.

- The [placement score](https://learn.microsoft.com/en-us/azure/virtual-machines/compute-placement-score)
  gives a high, medium or low chance for a size, a number of VMs, a region and a zone. It also says
  when a size is restricted or quota is missing.
- A similar request suggests how to
  [split VMs between sizes and zones](https://learn.microsoft.com/en-us/azure/virtual-machines/sku-mix-placement-score).
- The answer is valid only at the time of the request, so it would be asked for each check, not
  collected.
- It would be one more source next to past attempts, and must stay optional.
- To check then: the permission needed, the request limits, and whether to use the user's identity
  or the app's.

## Before building

The rules for existing resources come from two earlier scripts. Test them on VMs with Ultra Disk or hibernation, and on
scale sets with data disks: these cases were never tried on real resources.
