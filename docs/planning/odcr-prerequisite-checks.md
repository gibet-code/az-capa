# More prerequisite checks

**Status:** Draft. Nothing below is implemented.

**Issue:** [#30](https://github.com/gibet-code/az-capa/issues/30)

## Need

Coverage makes nine [checks](../specs/odcr-coverage-resource-types.md#configuration-prerequisites).
Two known cases are missing or always answer Unknown.

## 1. Resources that opt out of capacity reservations

A VM can have the setting `disableCapacityReservationAssignment`. Coverage ignores it.

What we know:

- Creating a test VM with this setting was refused, because the subscription didn't have
  the `Microsoft.Compute/OpenCapacityReservation` feature. No VM was created.
- So it is not known whether the setting applies only to open reservations, or also to the
  targeted ones that Coverage checks.

To find out before adding the check:

- How does Resource Graph show the setting when it is true, false or absent? Don't assume
  that absent means false.
- Does it block the association of a targeted reservation?
- Can it be changed on an existing VM?

## 2. Scale sets with two or three fault domains

A scale set that isn't limited to a single placement group passes with one fault domain and
fails above three. With two or three, the result is Unknown, because it depends on the VM
series.

To find out: which series accept two or three fault domains with a reservation, and where to
read this reliably. Without a reliable source, keep Unknown.

## Tests in Azure

Both need test resources in Azure. Creating them needs explicit approval each time.
