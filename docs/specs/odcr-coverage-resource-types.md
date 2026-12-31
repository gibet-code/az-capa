# ODCR Coverage resource types and evidence

## Status and ownership

Current API contract (schema version 5) for VMs, standalone Uniform VMSS and standard
VMSS-backed AKS pools.

This document owns resource identity, retrieval, assessment and response
semantics. The [Coverage report specification](odcr-coverage-report.md) owns UI,
filters, drawer and CSV behavior. See also
[backend architecture](../architecture/backend.md),
[coverage decisions](odcr-coverage-decisions.md) and
[frontend preferences](frontend-preferences.md).

ODCR means On-demand Capacity Reservation; VM means virtual machine; VMSS means
Virtual Machine Scale Set; AKS means Azure Kubernetes Service. Uniform and
Flexible are Azure VMSS orchestration modes. ARM means Azure Resource Manager;
ARG means Azure Resource Graph; CRG and CR mean Capacity Reservation Group and
Capacity Reservation.

Terms used below:

- **Canonical resource**: the resource represented by one report row and one
  manual decision ID. An AKS pool is represented once, not once per backing VMSS.
- **Aggregate resource**: a VMSS or AKS pool containing zero or more VM instances.
- **Model**: a VMSS resource's configuration, distinct from its VM instances.
  A pool may have several backing VMSS models.
- **Associated instances**: instance IDs listed as associated with a reservation.
  Association creates competing demand for its capacity; it does not prove that
  an instance is currently allocated to that reservation.
- **Capacity backing**: the number of current instances that matching reserved
  capacity can cover after accounting for other associated instances, calculated
  conservatively as described below.

## Canonical resources

| Resource type | Row and decision ID | Display |
| --- | --- | --- |
| `microsoft.compute/virtualmachines` | Full VM ID | VM name |
| `microsoft.compute/virtualmachinescalesets` | Full Uniform VMSS ID | VMSS name |
| `microsoft.containerservice/managedclusters/agentpools` | `{clusterId}/agentPools/{poolName}` | Cluster name / pool name |

Normalize full ARM IDs case-insensitively. A VMSS or pool counts as one resource,
including at zero scale; instances are evidence, not report weights.
Flexible-member VMs remain individual VM rows. Flexible parents, Uniform
instance child rows, non-VMSS AKS pools and resources created by AKS node
autoprovisioning (NAP) are not canonical rows.

Discover pools from caller-visible cluster profiles using the exact pool name;
separately indexed child resources and ARM pool GETs are not required.
Reconcile ownership before resource filtering, searching or aggregation:

- Correlate subscription, exact cluster node resource group and the VMSS
  `aks-managed-poolName` tag, case-insensitively. Do not parse generated names.
- Combine every unambiguously owned model under its pool and suppress those
  VMSS as separate rows. Filtering out a pool must not reveal its backing VMSS.
- Retain visible pools without backing evidence. Ambiguous candidates are
  suppressed as standalone rows, with uncertainty retained on affected pools.
- An unmatched tagged Uniform VMSS remains a standalone row with an explicit
  unresolved-owner issue, not an arbitrary pool assignment.
- Several owned models are not themselves an ownership conflict. No permanent
  one-model-per-pool guarantee is assumed.

An AKS row's resource group is the cluster group, not the node group. Constructing
an agent-pool ID proves neither visibility nor permission to edit it.

## Inventory and evidence boundaries

Five ARG query families supply the assessment:

| Family | Source | Scope |
| --- | --- | --- |
| VMs | `Resources`, VM resources | Selected subscriptions |
| Uniform VMSS models | `Resources`, explicit Uniform orchestration | Selected subscriptions |
| AKS pools | `Resources`, cluster `agentPoolProfiles` of type `VirtualMachineScaleSets` | Selected subscriptions |
| VMSS instances | `ComputeResources`, `microsoft.compute/virtualmachinescalesets/virtualmachines` | Selected subscriptions |
| CRGs and CRs | `Resources`, separate group/reservation records in one query | Caller-visible, without selected-subscription restriction |

Use ARG API `2022-10-01`, subscription batches of 500, pages of 1,000 and at most
four concurrent inventory queries. Single-page inventory costs `4 * B + 1`
requests for `B >= 1` subscription batches, excluding scope/reference-data
work. Continuations and retries add requests. Invalid pages, failed queries,
truncation without continuation and repeated tokens fail the report explicitly.

Resource-group, location, size and deployment filters are applied after
ownership reconciliation and assessment. They must not prune discovery or
associated demand. Reservation consumer IDs outside selected subscriptions,
page filters or readable resource metadata still count as competing demand.

Preserve configuration values as returned by Azure, including field presence
and types, before conversion. The retrieval boundary normalizes exact projected
integer `0`/`1` only for known computed prerequisite flags and the Flexible flag.
Capabilities nested in Azure configuration objects must remain strict booleans.
Missing/invalid evidence is not an empty collection, a false capability or a
successful default.

The implementation makes no reservation/instance ARM GETs, automatic ARM
fallback, per-consumer requests, report-triggered catalogue/mapping refreshes
or drawer-time Azure requests. Stored reference data is reused.

### Configuration sources

| Source | Configured CRG property |
| --- | --- |
| VM or VMSS instance | `properties.capacityReservation.capacityReservationGroup.id` |
| Uniform VMSS model | `properties.virtualMachineProfile.capacityReservation.capacityReservationGroup.id` |
| AKS desired pool | `agentPoolProfiles[].capacityReservationGroupID` |

Configured association is independent of capacity backing, allocation,
prerequisites and manual decisions. Return `configured`, `not_configured` or
`unknown` from the source configuration: a valid reference is configured even
when its CRG cannot be read; genuine property absence on readable configuration is not
configured; unavailable, null or malformed CRG configuration is Unknown.
These CRG rules differ from the optional prerequisite-reference rules below.
AKS never substitutes a backing-model/instance CRG for its desired reference.

### Current-instance inventory

Derive child parent IDs only from validated full instance IDs. Use each child's
effective CRG, actual size, location and zone, not model fallbacks.
`latestModelApplied` is diagnostic, not allocation or CRG-application proof.

Nonempty observed inventories take precedence over configured counts, including
missing/malformed counts, higher/lower counts and count-only duplicate
differences. Do not fabricate instance IDs or veto otherwise usable discovery
because counts differ.

Every backing VMSS with no observed instances still needs readable configuration
consistently reporting zero instances, unambiguous ownership, and fully retrieved
child inventory with no observable discovery conflict. Apply these requirements
even when another model has instances.
Missing pool backing or a configured pool count of zero alone cannot establish
an empty inventory. Conflicting duplicate configured counts prevent confirming
that a model has no instances. Genuine ownership, source-configuration and
cross-source conflicts must remain significant through repeated reconciliation.

ARG is caller-visible and eventually consistent; reads are non-atomic.
Completing pagination is not proof of unrestricted visibility or freshness.
Resources absent from all query results cannot be detected unless another
returned record references them.
Do not diagnose permission failures, update progress or permanent drift from
absence or differing desired/effective references alone.

## Capacity-backing assessment

The backend owns the calculation for all three types. For each distinct
matching reservation, after combining all owned models and deduplicating IDs:

```text
N = this resource's current instances confirmed against the reservation
Q = reported currentCapacity, or zero when absent/null on a readable reservation
O = all other associated instance IDs
P = min(N, max(0, Q - O))
```

Match effective CRG, size, region and actual placement. Same-subscription zonal
matching compares logical zones; cross-subscription matching resolves each
owner's subscription/region mapping and compares physical zones. Equal logical
labels across subscriptions are not sufficient. Regional matching needs no
physical-zone mapping. Never offset a deficit with capacity from a different
CRG/size/region/zone combination or credit one reservation once per model.

- Use valid nonnegative integer
  `properties.instanceView.utilizationInfo.currentCapacity` as Q regardless of
  provisioning state. Exclude booleans, strings and negative values.
- Absent/null runtime capacity on a readable reservation assesses zero confirmed
  units. Preserve the raw value as Unavailable and explain the assumption; it
  is not an observed zero. Invalid present capacity or unreadable required
  reservation evidence gives Unknown.
- `sku.capacity` and provisioning state are explanatory context, not fallback
  capacity or conditions for declaring backing. Configured/runtime disagreement
  alone is not a contradiction. Failed provisioning does not discard valid reported capacity
  or certify restart success.
- Q=0 establishes zero contribution without associated membership. Otherwise
  required membership must be complete and include the matching current
  instances. Associated IDs, not currently allocated IDs, establish competing demand.
  Reservation membership comes from each CR's `properties.virtualMachinesAssociated`,
  not the CRG-wide list. An ID in that list identifies an associated consumer of
  that specific reservation even when its optional inventory metadata is absent;
  count it as competing demand without independently matching its size or zone.
  This does not replace effective-configuration and placement checks for the
  current instances being assessed.
- Valid allocated IDs absent from required complete associated membership are
  local contradictions: affected resources become Unknown. Do not silently
  union the lists. Missing optional allocation data or names alone does not make
  backing Unknown.
- Multiple unresolved competing matches, unavailable required matching inputs,
  referenced-but-missing owned instances and conflicting required duplicates
  give Unknown. Preserve known contributions and contradictions.
- Confirmed unassociated or unmatched instances contribute zero and stay in the
  denominator. All current instances count, including stopped/deallocated ones;
  Coverage neither retrieves nor exposes power state.

For complete nonempty assessments, sum P across distinct reservations and compare
with all current instances:

| Response status key | Display | Count semantics |
| --- | --- | --- |
| `protected` | Fully backed | Backed equals current |
| `partially_protected` | Partially backed | Positive backed count below current |
| `not_protected` | Not backed | Zero backed count |
| `unknown` | Unknown | Overall backed count null; retain current count if established |
| `no_current_instances` | No current instances | Confirmed empty inventory, counts 0/0 |

A listed VM has one current instance and cannot be Partially backed or No
current instances. Required uncertainty takes precedence over known positive
or negative contributions; do not clamp inconsistent sums into success.

Backing is a conservative snapshot lower bound, not observed allocation,
ownership of particular reserved units, SLA certification, verified restart
success or future scale-out capacity. An allocated VM can be Not backed under
competing demand; an unallocated VM can be Fully backed. Failed/Unknown
prerequisites alone do not invalidate otherwise complete backing evidence.

## Schema-5 response

The envelope is `{count, metadata, value, protectionDetails}` with
`metadata.schemaVersion: 5`. Backend, frontend and demo all require this contract.

Common rows retain identity/subscription/resource-group/location/size, paired
`logicalZones`/`physicalZones`, configured CRG ID/name, Business Context,
`odcrCoverage`, exhaustive prerequisites, `configuredAssociation` and:

```json
{
  "protection": {
    "status": "partially_protected",
    "reason": "Only part of current demand has conservative matching capacity.",
    "currentInstanceCount": 3,
    "backedInstanceCount": 2
  }
}
```

Unknown association includes a reason. Protection always includes a reason;
counts are nonnegative integers when established and null otherwise, with
`backed <= current`. Unknown backing has a null overall backed count.

`typeDetails` is small: VM `isVmssFlexible`; pool `clusterId`, `clusterName`,
`nodeResourceGroup`, and optional single-model backing-name/CRG fields; Uniform
VMSS currently emits `{}`. Pool `name` is the pool name. Single-model convenience
fields are not authoritative for multiple models: the UI compares shared
evidence. Do not add a separate `resourceKind` or duplicate pool identity.

Known regional zones use `[]`. Physical zones are null when mapping is
unresolved; when present they correspond positionally to logical zones.
Presentation may sort copied display values, never independently mutate these
paired arrays. Missing optional names do not erase known IDs.

Rows contain resource-level summaries. Reservation-specific capacity,
membership, and allocation evidence belongs in the shared details below, not
singular reservation-summary fields on each row. Neither rows nor shared
details contain desired-instance counts or power state.
Allocation Events retains its independent power-state contract.

### Shared detail records and evidence validation

`protectionDetails` has exactly five normalized-ID maps:

| Map | Main fields beyond ID/metadata |
| --- | --- |
| `resources` | `modelIds`, `instanceIds`, `matchingReservationIds`, `unmatchedInstanceIds`, `contributions`, `issues` |
| `models` | `ownerResourceId`, native `capacityReservationGroupId`, `configuredAssociation`, `instanceIds` |
| `instances` | `ownerResourceId`, `modelId`, actual size/location/zones, effective `capacityReservationGroupId`, `configuredAssociation`, `latestModelApplied` |
| `capacityReservationGroups` | `reservationIds`, retaining discovered children and explicit references |
| `capacityReservations` | `capacityReservationGroupId`, matching metadata, `currentCapacity`, `currentCapacityState`, `assessedCapacity`, `configuredCapacity`, `provisioningState`, `associatedInstanceIds`, `allocatedInstanceIds` |

All collection fields above use `EvidenceIds`: `{state, ids}` with sorted,
deduplicated normalized IDs and state `complete`, `incomplete`, `unavailable`
or `invalid`. Only complete lists permit full totals, including genuine zero.
Unavailable has no known IDs; incomplete/invalid preserves valid observed IDs.
Do not infer completeness from a list's presence.

Every record has `issues: [{code, field, message, relatedIds}]`; `field` may be
null, and `relatedIds` is a normalized, deduplicated list. Source maps also have
`sourceState: available|unavailable|invalid` and nullable optional metadata.
`resources` is an assessment/reference map, not another source object.
Record IDs equal map keys. Required references resolve to records or explicit
unavailable/invalid placeholder records. Associated instance IDs belonging to
other resources need not resolve to optional instance metadata and must not
trigger lookups.

Contributions keyed by matching reservation ID contain nullable
`currentInstanceCount`, `otherAssociatedInstanceCount` and `backedInstanceCount`
for N/O/P. These are backend results, not a second frontend calculation.
Q=0 may establish P=0 without establishing N/O from missing membership.

`currentCapacityState` is `available|unavailable|invalid`; raw `currentCapacity`
is the observed integer or null. `assessedCapacity` is that integer, zero under
the absent/null rule above, or null for unusable required evidence.
Distinguish assumed zero capacity, provisioning-state issues, and differences
between configured and reported capacity.

Malformed API responses fail explicitly; they are not Unknown assessments due
to missing Azure evidence. Validate states and counts, and ensure required
references resolve to detail records or explicit unavailable/invalid
placeholders before returning the response.
Details must include evidence beyond the visible table page, retaining demand
from other associated instances.

## Configuration prerequisites

The nine implemented checks are configuration-only. Structural applicability
does not depend on scale or backing visibility. For each applicable check,
known incompatibility wins over Unknown; otherwise all required sources must
pass. AKS uses the configured pool profile plus every backing VMSS where both expose
settings; tag and placement checks use models only.

Duplicate native VM, model and desired-pool prerequisite inputs are retained
through reconciliation rather than selecting whichever configuration arrives
first. Evaluate each retained source for the applicable check: Failed wins over
Unknown, otherwise every source must pass. Enrich every retained size/region
pair from the stored catalogue. Combine a model's duplicate versions before
counting affected/total models, so duplicate rows do not inflate diagnostics.
This does not change the observed-inventory exception for count-only differences.

| Key, in definition/result order | Azure configuration evidence and rule |
| --- | --- |
| `regularPriority` | VM `priority`, model `virtualMachineProfile.priority`, pool `scaleSetPriority`. Case-insensitive Regular passes; genuine omission on readable configuration uses documented Regular default; Spot/Low/SpotPlus fails; null, blank, malformed or unrecognized is Unknown. No eviction-policy fallback. |
| `dedicatedHost` | VM `host` and `hostGroup`; model `hostGroup`; pool `hostGroupID`. Configured host/group fails; verified absence passes; unusable references/source are Unknown. |
| `availabilitySet` | VM `availabilitySet` reference follows the same reference rules. Not applicable to VMSS or AKS pool rows, irrespective of backing evidence. Fault domains are not availability-set membership. |
| `proximityPlacementGroup` | VM/model `proximityPlacementGroup`, pool `proximityPlacementGroupID`. Any configured required reference fails; all verified absent passes; unresolved evidence is Unknown. |
| `ultraDisk` | VM/model `additionalCapabilities.ultraSSDEnabled`, pool `enableUltraSSD`. True fails, false passes. An omitted optional flag, or omitted `additionalCapabilities` object on a readable VM/VMSS configuration, passes with an explanation that Ultra Disk is assumed disabled. Null/malformed containing object or flag is Unknown; do not infer support from disk-array contents. |
| `legacyVMNVA` | Use the VM's own tags or every backing VMSS resource's tags. Presence of the `LegacyVMNVA` key, matched case-insensitively, fails regardless of its value. Readable empty/omitted/null tag objects pass; malformed/unavailable tags or unresolved ownership are Unknown. Do not substitute pool, cluster, subscription or instance tags. This is an SLA exclusion, not proof association is blocked. |
| `vmssPlacementModel` | Structurally Not applicable to VMs. Every required model uses native `singlePlacementGroup` and `platformFaultDomainCount`: true single-placement or a valid positive integer count above three fails; false plus one passes (Max Spreading); false plus two/three is Unknown without verified series evidence. Missing/malformed settings are Unknown; no pool defaults or live series catalogue. |
| `vmSkuSupport` | The configured size/region and every backing VMSS size/region pair use stored `supportedCapacityReservationTypes`. A well-formed value containing Azure's `Targeted` reservation-type token passes regardless of `capacityReservationSupported`; recognized types excluding `Targeted` fail. An explicitly stored null is reported as Unsupported. An absent key in an older catalogue record requests administrator refresh and is Unknown; malformed/empty/unrecognized-only evidence, missing records and lookup failures are Unknown. |
| `hibernation` | VM `additionalCapabilities.hibernationEnabled`: true fails; false passes. An omitted optional flag or containing `additionalCapabilities` object passes with an explanation that hibernation is assumed disabled. Unusable/null/malformed evidence is Unknown. Not applicable to Uniform VMSS or standard AKS pool rows; Flexible-member VMs follow the VM rule. |

For Dedicated Host, availability-set and PPG checks, an omitted or explicitly
null optional reference on a readable source is unconfigured. A present Compute
reference object with missing/null/blank/malformed `id`, including `{}`, is
Unknown. AKS uses direct reference IDs; blank/malformed/wrong-type is Unknown.
Do not apply these reference defaults to CRG association or unavailable sources.

Only the documented per-check omission policies supply defaults. Numeric/string
capabilities are not booleans. The catalogue retains raw comma-separated types
or explicit null alongside the existing support boolean; genuine capability
omission on refresh becomes present null, not an old absent key. Malformed
evidence and collection failures must not be normalized to null.
Deduplicate required size/region pairs; no automatic refresh or migration.
Row enrichment retains raw records and explicit lookup diagnostics only; the
stored catalogue support boolean is not a second row-level eligibility result.

Every evaluated row returns nine unique explicit results in metadata definition
order: `key`, `status` and optional `reason`, `observedValue`, `resourceId`.
Metadata definitions declare `applicableResourceTypes`; there is no
`defaultStatus`; a missing result must not be interpreted as Passed.
Statuses are Passed, Failed, Unknown and Not applicable. Any Failed rolls up
to Unsupported; otherwise any Unknown to Unknown; otherwise Supported.
All supported types are evaluated by the report pipeline, not null placeholders.

Keep assumptions on Passed results and specific causes on Unknown results.
Several owned models' Failed/Unknown reasons include affected/total counts per
cause before combining desired-pool or unresolved-owner evidence. Do not guess
why a source is absent or infer model application from configuration.
Missing/duplicate/out-of-order results, invalid statuses and inconsistent
applicability are contract errors, not reassuring fallbacks.

## Decisions and persistent state

The [decision contract](odcr-coverage-decisions.md) owns editing/authorization.
Listing and decision writes use the same resource-ownership rules and the
requesting user's permitted scope.
The existing normalized full-ID storage keys/audit remain unchanged.

Pool decisions belong to agent-pool IDs, not backing VMSS. No automatic decision
transfer occurs when an unresolved standalone VMSS later resolves to a pool,
or when workloads move to a differently named pool. Recreating the same ARM
resource ID can expose its old decision; the application does not distinguish
successive resources created with the same ID.
These are release considerations, not implicit migration work.

The response is rebuilt per request, not persisted as a row cache. Schema-5
deployment requires coordinated API, frontend, and demo updates plus a page
reload, not a decision or version-1 browser-preference reset.
App Scope, Business Context and zone mapping
formats are unchanged. The SKU reservation-types field is the reference-data
addition; old records remain readable with the explicit Unknown/refresh rule.

## Known limits

- AKS pools without a scale set and nodes created by node autoprovisioning are not listed.
- `disableCapacityReservationAssignment` is not checked, so a resource that opts out of
  capacity reservations can be reported as Supported.
- Scale sets with two or three fault domains stay Unknown for placement.
- Coverage describes current instances. It doesn't say if there is room for an upgrade or a
  scale-out, or if the user has the rights to associate a resource.
- Decisions are not moved or deleted automatically.

## Public references

- [ODCR overview and restrictions](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-overview)
- [Uniform VMSS association and placement](https://learn.microsoft.com/en-us/azure/virtual-machines/capacity-reservation-associate-virtual-machine-scale-set)
- [AKS capacity reservation groups](https://learn.microsoft.com/en-us/azure/aks/use-capacity-reservation-groups)
- [AKS agent-pool properties](https://learn.microsoft.com/en-us/azure/templates/microsoft.containerservice/2024-10-01/managedclusters/agentpools)
- [Compute VMSS properties](https://learn.microsoft.com/en-us/azure/templates/microsoft.compute/2024-11-01/virtualmachinescalesets)
- [ARG supported tables](https://learn.microsoft.com/en-us/azure/governance/resource-graph/reference/supported-tables-resources)
- [MANA opt-out and LegacyVMNVA SLA caveat](https://learn.microsoft.com/en-us/azure/virtual-network/accelerated-networking-mana-network-virtual-appliance-opt-out)
- [Microsoft tagging policy source](https://github.com/Azure/azure-policy/blob/f00a11fea9d0ed9db48f9eed7d1fa04ff7a9810e/built-in-policies/policyDefinitions/Compute/MANAExistingVMNVASupport_Modify.json)
- [AKS node-pool resizing](https://learn.microsoft.com/en-us/azure/aks/resize-node-pool)

API property definitions are not proof that ARG always returns fresh, complete
values. [ADR 0002](../decisions/0002-odcr-coverage-azure-evidence.md) gives what was tested
in Azure, and its limits.
