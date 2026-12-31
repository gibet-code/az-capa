# ADR 0002: Azure behavior behind the Coverage rules

## Status

Accepted and implemented.

## Context

Coverage decides whether a resource can use a capacity reservation and how much of it is
backed. Azure documentation leaves some points open, so they were tested in December 2026 on
temporary resources, in one region and one zone.

## What was observed

**Scale sets and AKS pools**

- The model and each instance have their own association and allocation. With two instances,
  a change of the model could be applied to none, one or both of them.
- Scaling from 1 to 2, to 0, then to 1 kept the identity of the scale set.
- The reservation group of the first system pool didn't apply to pools added later. Each
  pool needs its own.
- With a preview feature that updates an existing pool, the pool's setting changed before
  its scale set did.
- One pool gave one row, without an extra row for its scale set.

**Prerequisites on VMs**

- Ultra Disk support turned on blocked the association, even without any data disk. Turning
  it off allowed it.
- Hibernation support turned on blocked the association, for a running or a deallocated VM.
  Turning it off on the same VM allowed it.
- Two VM sizes listing `Targeted` accepted a reservation although
  `capacityReservationSupported` was false. A size listing no type was refused.

## Decision

- Read association from the configuration, and backing from the instances. Never replace one
  with the other.
- Keep a pool's own setting even when its scale sets differ, and show the difference.
- Fail the Ultra Disk and hibernation checks when the capability is on, whether it is used or
  not.
- Decide size support from the list of reservation types, not from the support flag.

The rules are in the [Coverage resource contract](../specs/odcr-coverage-resource-types.md).

## Limits

- Not tested: several zones, regional reservations, shared reservations under pressure,
  replacement of a pool's scale sets, and users with partial access.
- Ultra Disk and hibernation were tested on VMs, not on scale sets.
- Resource Graph can lag behind Azure. Its delay was not measured.
- When a capability is absent, the app assumes that it is off. This was not confirmed.

## Revisit triggers

- Azure changes the prerequisites of capacity reservations.
- A resource gives a result that contradicts Azure.
