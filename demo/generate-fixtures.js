const fs = require("node:fs");

const REFERENCE_TIME = "2026-01-31T12:00:00.000Z";
const RESOURCE_TYPES = [
  "microsoft.compute/virtualmachines",
  "microsoft.compute/virtualmachinescalesets",
  "microsoft.containerservice/managedclusters/agentpools",
];
const REQUIREMENTS = [
  { key: "regularPriority", label: "Not an Azure Spot instance", failureReason: "Spot VMs aren't supported by on-demand capacity reservations." },
  { key: "dedicatedHost", label: "No dedicated host", failureReason: "VMs deployed on Azure Dedicated Hosts aren't supported by ODCR." },
  { key: "availabilitySet", label: "No availability set", failureReason: "Availability sets aren't supported by ODCR. The VM's update-domain placement is inherited from this availability set and isn't reported as a separate failure." },
  { key: "proximityPlacementGroup", label: "No proximity placement group", failureReason: "Proximity placement groups are an unsupported ODCR deployment constraint." },
  { key: "ultraDisk", label: "Ultra Disk capability disabled", failureReason: "Ultra capability is enabled and is not supported by ODCR." },
  { key: "legacyVMNVA", label: "Eligible for the ODCR capacity SLA (no LegacyVMNVA tag)", failureReason: "The ODCR SLA doesn't apply to deployments using the LegacyVMNVA tag." },
  { key: "vmssPlacementModel", label: "VMSS placement model" },
  { key: "vmSkuSupport", label: "VM SKU supports ODCR", failureReason: "This VM SKU doesn't support on-demand capacity reservations in this region." },
  { key: "hibernation", label: "Hibernation capability disabled", failureReason: "Hibernation capability is enabled. Azure does not support associating this VM with a capacity reservation group." },
].map((definition) => ({
  ...definition,
  applicableResourceTypes: ["availabilitySet", "hibernation"].includes(definition.key)
    ? RESOURCE_TYPES.slice(0, 1)
    : definition.key === "vmssPlacementModel" ? RESOURCE_TYPES.slice(1) : [...RESOURCE_TYPES],
}));

function prerequisites(resourceType, overrides = {}) {
  const results = REQUIREMENTS.map((definition) => ({
    key: definition.key,
    status: definition.applicableResourceTypes.includes(resourceType) ? "Passed" : "Not applicable",
    ...overrides[definition.key],
  }));
  return {
    odcrRequirements: results,
    odcrSupportabilityStatus: results.some((result) => result.status === "Failed") ? "Unsupported"
      : results.some((result) => result.status === "Unknown") ? "Unknown" : "Supported",
  };
}

function aggregatePrerequisites(resourceType, scenario) {
  if (resourceType === RESOURCE_TYPES[2] && scenario === 4) {
    return prerequisites(resourceType, Object.fromEntries(
      REQUIREMENTS.filter((definition) => definition.applicableResourceTypes.includes(resourceType))
        .map((definition) => [definition.key, {
          status: "Unknown",
          reason: "No backing VMSS model matched the synthetic pool's usable ownership inputs.",
        }])
    ));
  }
  if (scenario % 3 === 1 || resourceType === RESOURCE_TYPES[2] && scenario === 5) {
    return prerequisites(resourceType, {
      legacyVMNVA: { status: "Failed", reason: "The synthetic backing model has a LegacyVMNVA tag key (its value is irrelevant to SLA eligibility)." },
    });
  }
  if (scenario % 3 === 2) {
    return prerequisites(resourceType, {
      vmssPlacementModel: {
        status: "Unknown", observedValue: "platformFaultDomainCount: 2",
        reason: "The synthetic model has two fault domains without verified series-specific support.",
      },
    });
  }
  return prerequisites(resourceType, {
    ultraDisk: { status: "Passed", observedValue: "Disabled (assumed)", reason: "The optional Ultra capability property was omitted on the readable synthetic sources; treated as disabled under the reporting policy." },
  });
}

function unusedHoursForDay(day, seed, deleted) {
  if (deleted) return day >= 15 + Math.floor(seed / 3) * 2 ? 0 : 4 + (day * 3 + seed) % 17;
  const scenario = ["efficient", "persistent", "reduced", "recent", "intermittent", "growing"][seed % 6];
  switch (scenario) {
    case "efficient":
      return (day + seed) % (5 + seed % 4) === 0 ? 0.25 * (1 + Math.floor(seed / 6)) : 0;
    case "persistent":
      return 18 + (day * 5 + seed * 3) % 7;
    case "reduced":
      return day < 14 + Math.floor(seed / 6) * 3 ? 18 + (day + seed) % 7 : ((day + seed) % 5) * 0.25;
    case "recent":
      return day < 10 + seed % 8 ? 0 : 7 + (day * 3 + seed) % 16;
    case "intermittent":
      return (day + seed * 3) % 7 < 2 ? 10 + (day + seed) % 12 : ((day + seed) % 4) * 0.5;
    default:
      return Math.min(24, Math.max(0, day - (4 + seed % 5)) * 0.75 + ((day + seed) % 4) * 0.25);
  }
}

function coverageDecision(decision, priority = null) {
  return decision ? {
    decision, priority,
    note: decision === "required" ? "Synthetic workload: review coverage before the next release." : "Synthetic non-critical workload.",
    updatedAt: "2026-01-29T12:00:00.000Z",
    updatedBy: { tenantId: "demo", objectId: "demo-editor", displayName: "Demo editor" },
  } : null;
}

const evidenceIds = (ids = [], state = "complete") => ({ state, ids: [...new Set(ids)].sort() });
const association = (id) => ({ status: id ? "configured" : "not_configured" });
const issue = (code, field, message, relatedIds = []) => ({ code, field, message, relatedIds });

function assessProtection(row, details) {
  const resource = details.resources[row.id];
  resource.contributions = {};
  const current = resource.instanceIds.state === "complete" ? resource.instanceIds.ids.length : null;
  const unknown = (reason) => ({ status: "unknown", reason, currentInstanceCount: current, backedInstanceCount: null });
  let failure = null;
  if ([resource.modelIds, resource.instanceIds, resource.matchingReservationIds, resource.unmatchedInstanceIds]
    .some((list) => list.state !== "complete") || resource.issues.some((entry) => entry.code === "inventory_conflict")) {
    failure = "Current instance inventory or required ownership evidence is unavailable or conflicting.";
  }
  if (resource.modelIds.ids.some((id) => details.models[id].sourceState !== "available"
    || details.models[id].instanceIds.state !== "complete")) {
    failure = "Required backing model or its instance inventory is unavailable or incomplete.";
  }
  if (current === 0) {
    if (failure || !resource.modelIds.ids.length) return unknown(failure || "No readable backing model confirms zero inventory.");
    return {
      status: "no_current_instances", reason: "Readable, unambiguously owned models configured for zero and complete inventory confirm no current instances.",
      currentInstanceCount: 0, backedInstanceCount: 0,
    };
  }
  let backed = 0;
  for (const id of resource.instanceIds.ids) {
    const instance = details.instances[id];
    if (instance.sourceState !== "available" || instance.configuredAssociation.status === "unknown") {
      failure = "Required effective instance configuration is unavailable.";
    }
    if (instance.configuredAssociation.status === "configured") {
      const group = details.capacityReservationGroups[instance.capacityReservationGroupId];
      if (!group || group.sourceState !== "available" || group.reservationIds.state !== "complete") {
        failure = "Required reservation-group discovery evidence is unavailable or incomplete.";
      }
      if (!instance.vmSize || !instance.location || !Array.isArray(instance.physicalZones)
        || instance.physicalZones.length !== instance.logicalZones.length
        || instance.physicalZones.some((zone) => typeof zone !== "string" || !zone)) {
        failure = "Required actual placement or physical-zone mapping is unavailable.";
      }
    }
  }
  const assigned = new Set();
  for (const reservationId of resource.matchingReservationIds.ids) {
    const reservation = details.capacityReservations[reservationId];
    const own = resource.instanceIds.ids.filter((id) => {
      const instance = details.instances[id];
      return instance.capacityReservationGroupId === reservation.capacityReservationGroupId
        && instance.vmSize === reservation.vmSize && instance.location === reservation.location
        && JSON.stringify(instance.physicalZones) === JSON.stringify(reservation.physicalZones);
    });
    const contribution = {
      currentInstanceCount: own.length, otherAssociatedInstanceCount: null, backedInstanceCount: null,
    };
    resource.contributions[reservationId] = contribution;
    if (own.some((id) => assigned.has(id))) failure = "Competing reservation matches cannot credit an instance twice.";
    own.forEach((id) => assigned.add(id));
    const group = details.capacityReservationGroups[reservation.capacityReservationGroupId];
    if (reservation.sourceState !== "available" || group.sourceState !== "available"
      || group.reservationIds.state !== "complete" || reservation.assessedCapacity === null) {
      failure = "Required reservation or capacity evidence is unavailable or invalid.";
      continue;
    }
    const associated = reservation.associatedInstanceIds;
    if (associated.state === "complete") {
      contribution.otherAssociatedInstanceCount = associated.ids.filter((id) => !resource.instanceIds.ids.includes(id)).length;
    }
    if (reservation.assessedCapacity === 0) {
      contribution.backedInstanceCount = 0;
      continue;
    }
    if (associated.state !== "complete" || own.some((id) => !associated.ids.includes(id))) {
      failure = "Required associated membership is unavailable, incomplete or contradictory.";
      continue;
    }
    if (reservation.allocatedInstanceIds.ids.some((id) => !associated.ids.includes(id))) {
      failure = "Allocated membership contradicts complete associated membership.";
      continue;
    }
    contribution.backedInstanceCount = Math.min(own.length,
      Math.max(0, reservation.assessedCapacity - contribution.otherAssociatedInstanceCount));
    backed += contribution.backedInstanceCount;
  }
  if (failure) return unknown(failure);
  if (backed > current) throw new Error("Synthetic contributions exceed current inventory.");
  return {
    status: backed === current ? "protected" : backed ? "partially_protected" : "not_protected",
    reason: backed === current ? "Reported matching capacity covers current instances after other associated demand."
      : backed ? "Associated demand exceeds matching capacity."
        : "No restart capacity is assured for current instances under the reported configuration and associated demand.",
    currentInstanceCount: current, backedInstanceCount: backed,
  };
}

function buildProtectionDetails(rows, groups, reservations) {
  const details = {
    resources: {}, models: {}, instances: {}, capacityReservationGroups: {}, capacityReservations: {},
  };
  const source = (record) => ({
    id: record.id, sourceState: "available", name: record.name ?? null,
    subscriptionId: record.subscriptionId, subscriptionName: record.subscriptionName,
    resourceGroup: record.resourceGroup, location: record.location, issues: [],
  });
  for (const group of groups) details.capacityReservationGroups[group.id] = {
    ...source(group), reservationIds: evidenceIds(reservations.filter((cr) =>
      cr.resourceExists && cr.capacityReservationGroupId === group.id).map((cr) => cr.id)),
  };
  for (const reservation of reservations.filter((cr) => cr.resourceExists)) {
    details.capacityReservations[reservation.id] = {
      ...source(reservation), capacityReservationGroupId: reservation.capacityReservationGroupId,
      vmSize: reservation.vmSize, logicalZones: reservation.logicalZone ? [reservation.logicalZone] : [],
      physicalZones: reservation.physicalZone ? [reservation.physicalZone] : [],
      currentCapacity: reservation.name === "cr-demo-3" ? (reservation.capacityReservationGroupId === groups[0].id ? 4 : 3) : reservation.reservedQuantity,
      currentCapacityState: "available",
      assessedCapacity: reservation.name === "cr-demo-3" ? (reservation.capacityReservationGroupId === groups[0].id ? 4 : 3) : reservation.reservedQuantity,
      configuredCapacity: reservation.reservedQuantity,
      provisioningState: reservation.name === "cr-demo-3" ? "Failed" : "Succeeded",
      associatedInstanceIds: evidenceIds(), allocatedInstanceIds: evidenceIds(),
    };
    if (reservation.name === "cr-demo-3") {
      const currentCapacity = details.capacityReservations[reservation.id].currentCapacity;
      details.capacityReservations[reservation.id].issues.push(
        issue("operation_not_succeeded", "provisioningState",
          `Azure reports this reservation's provisioning state as Failed. Capacity backing is assessed using the ${currentCapacity} reserved units Azure currently reports. Check the reservation in Azure for details of the failed operation.`),
        issue("capacity_difference", "configuredCapacity",
          `Configured quantity: ${reservation.reservedQuantity} units; Azure-reported current capacity: ${currentCapacity} units. Capacity backing uses the reported current capacity.`),
      );
    }
  }
  const addInstance = (row, model, reservation, index, configured = true) => {
    const id = model ? `${model.id}/virtualmachines/${index}` : row.id;
    const instance = {
      ...source({ ...row, id, name: model ? `${model.name}_${index}` : row.name }),
      ownerResourceId: row.id, modelId: model?.id ?? null,
      vmSize: reservation?.vmSize ?? row.vmSize, location: reservation?.location ?? row.location,
      logicalZones: reservation ? [...reservation.logicalZones] : [],
      physicalZones: reservation ? [...reservation.physicalZones] : [],
      capacityReservationGroupId: configured ? reservation?.capacityReservationGroupId ?? null : null,
      configuredAssociation: association(configured ? reservation?.capacityReservationGroupId : null),
      latestModelApplied: model ? model.capacityReservationGroupId === (configured ? reservation?.capacityReservationGroupId ?? null : null) : null,
    };
    details.instances[id] = instance;
    details.resources[row.id].instanceIds.ids.push(id);
    if (model) model.instanceIds.ids.push(id);
    if (reservation && configured) {
      reservation.associatedInstanceIds.ids.push(id);
      if (index % 2 === 0) reservation.allocatedInstanceIds.ids.push(id);
    }
    return instance;
  };
  for (const row of rows) {
    row.configuredAssociation = association(row.capacityReservationGroupId);
    const resource = details.resources[row.id] = {
      id: row.id, modelIds: evidenceIds(), instanceIds: evidenceIds(), matchingReservationIds: evidenceIds(),
      unmatchedInstanceIds: evidenceIds(), contributions: {}, issues: [],
    };
    const group = groups.find((candidate) =>
      candidate.subscriptionId === row.subscriptionId && candidate.location === row.location);
    const scenario = groups.indexOf(group);
    const crs = details.capacityReservationGroups[group.id].reservationIds.ids.map((id) => details.capacityReservations[id]);
    if (row.resourceType === RESOURCE_TYPES[0]) {
      const index = Number(row.name.split("-").at(-1)) - 1;
      const matched = index < 4 && index !== 2 && !(index === 1 && scenario === 0);
      const cr = crs[index === 1 ? 1 : 0];
      const instance = addInstance(row, null, cr, index, matched);
      if (index === 5) {
        instance.capacityReservationGroupId = group.id;
        instance.configuredAssociation = association(group.id);
        instance.vmSize = "Standard_F2s_v2";
      }
      if (index === 4 && scenario === 4) {
        instance.configuredAssociation = { status: "unknown", reason: "Effective configuration is unavailable." };
        instance.issues.push(issue("configuration_unavailable", "configuredAssociation", "Effective configuration is unavailable."));
      }
      if (index === 4 && scenario === 2) {
        const cross = Object.values(details.capacityReservations)[1];
        Object.assign(instance, {
          capacityReservationGroupId: cross.capacityReservationGroupId,
          configuredAssociation: association(cross.capacityReservationGroupId),
          vmSize: cross.vmSize, logicalZones: ["1"], physicalZones: [null],
        });
        instance.issues.push(issue("zone_mapping_unavailable", "physicalZones", "Required owner-specific physical-zone mapping is unavailable."));
      }
      Object.assign(row, {
        vmSize: instance.vmSize, logicalZones: instance.logicalZones, physicalZones: instance.physicalZones,
        capacityReservationGroupId: instance.capacityReservationGroupId,
        capacityReservationGroupName: groups.find((candidate) => candidate.id === instance.capacityReservationGroupId)?.name ?? null,
        configuredAssociation: { ...instance.configuredAssociation },
      });
      continue;
    }
    const pool = row.resourceType === RESOURCE_TYPES[2];
    if (pool && scenario === 4) {
      resource.modelIds = evidenceIds([], "unavailable");
      resource.instanceIds = evidenceIds([], "unavailable");
      resource.issues.push(issue("ownership_unavailable", "modelIds", "No backing model can be resolved; desired zero alone cannot prove empty inventory."));
      continue;
    }
    const zero = pool ? scenario === 5 : scenario === 4;
    const modelCount = pool && scenario === 0 ? 2 : 1;
    for (let modelIndex = 0; modelIndex < modelCount; modelIndex += 1) {
      const modelId = pool
        ? `/subscriptions/${row.subscriptionId}/resourcegroups/${row.typeDetails.nodeResourceGroup}/providers/microsoft.compute/virtualmachinescalesets/aks-${row.name}-${scenario}-${modelIndex}-vmss`
        : row.id;
      const model = details.models[modelId] = {
        ...source({ ...row, id: modelId, name: modelId.split("/").at(-1) }),
        ownerResourceId: row.id, capacityReservationGroupId: pool ? group.id : row.capacityReservationGroupId,
        configuredAssociation: association(pool ? group.id : row.capacityReservationGroupId), instanceIds: evidenceIds(),
      };
      resource.modelIds.ids.push(modelId);
      const count = zero ? 0 : scenario === 0 || !pool && scenario === 2 ? 1 : 2;
      for (let index = 0; index < count; index += 1) {
        const crossSubscription = !pool && scenario === 2;
        const reservation = crossSubscription ? Object.values(details.capacityReservations)[2]
          : crs[pool ? modelIndex === 1 || scenario === 1 ? 2 : 1 : 2];
        const instance = addInstance(row, model, reservation, index, pool ? scenario !== 2 : scenario !== 3);
        if (crossSubscription) instance.logicalZones = ["2"];
      }
      if (!pool && scenario === 5) {
        model.instanceIds.state = "incomplete";
        resource.instanceIds.state = "incomplete";
        resource.issues.push(issue("incomplete_inventory", "instanceIds",
          "Current instance discovery is incomplete; only known instances are shown.", [model.id]));
      }
    }
    if (pool && scenario === 0) {
      row.capacityReservationGroupId = null;
      row.capacityReservationGroupName = null;
      row.configuredAssociation = association(null);
    }
    if (pool && scenario === 3) {
      const reservation = crs[1];
      reservation.currentCapacity = null;
      reservation.currentCapacityState = "invalid";
      reservation.assessedCapacity = null;
      reservation.issues.push(issue("invalid_capacity", "currentCapacity", "A malformed present capacity cannot be treated as zero."));
    }
  }
  // Full IDs without optional metadata still consume shared reservation capacity.
  const shared = Object.values(details.capacityReservations)[2];
  shared.associatedInstanceIds.ids.push(`/subscriptions/${groups[1].subscriptionId}/resourcegroups/rg-demo-outside/providers/microsoft.compute/virtualmachines/vm-demo-outside`);
  for (const reservation of Object.values(details.capacityReservations)) {
    reservation.associatedInstanceIds = evidenceIds(reservation.associatedInstanceIds.ids);
    reservation.allocatedInstanceIds = evidenceIds(reservation.allocatedInstanceIds.ids);
  }
  const missingCapacity = details.capacityReservations[
    details.capacityReservationGroups[groups[4].id].reservationIds.ids[1]];
  Object.assign(missingCapacity, {
    currentCapacity: null, currentCapacityState: "unavailable", assessedCapacity: 0,
    associatedInstanceIds: evidenceIds([], "unavailable"), allocatedInstanceIds: evidenceIds([], "unavailable"),
  });
  missingCapacity.issues.push(
    issue("capacity_unavailable", "currentCapacity", "Current capacity is absent on a readable reservation; conservatively assess zero, not an observed zero."),
    issue("membership_unavailable", "associatedInstanceIds", "Associated membership is unavailable; it is unnecessary to establish zero contribution."),
    issue("allocation_unavailable", "allocatedInstanceIds", "Allocation membership is unavailable."),
  );
  const incomplete = details.capacityReservations[
    details.capacityReservationGroups[groups[2].id].reservationIds.ids[0]];
  incomplete.associatedInstanceIds.state = "incomplete";
  incomplete.issues.push(issue("membership_incomplete", "associatedInstanceIds", "Only observed membership IDs are known; no complete total can be reported."));
  for (const row of rows) {
    const resource = details.resources[row.id];
    resource.instanceIds = evidenceIds(resource.instanceIds.ids, resource.instanceIds.state);
    resource.modelIds = evidenceIds(resource.modelIds.ids, resource.modelIds.state);
    const matching = new Set();
    for (const id of resource.instanceIds.ids) {
      const instance = details.instances[id];
      const matches = Object.values(details.capacityReservations).filter((cr) =>
        instance.capacityReservationGroupId === cr.capacityReservationGroupId
        && instance.vmSize === cr.vmSize && instance.location === cr.location
        && JSON.stringify(instance.physicalZones) === JSON.stringify(cr.physicalZones));
      if (matches.length) matches.forEach((cr) => matching.add(cr.id));
      else resource.unmatchedInstanceIds.ids.push(id);
      if (instance.capacityReservationGroupId !== row.capacityReservationGroupId) {
        resource.issues.push(issue("configuration_difference", "capacityReservationGroupId",
          "Configured resource and effective instance CRG references differ; backing uses actual instance evidence.", [id]));
      }
    }
    resource.matchingReservationIds = evidenceIds([...matching]);
    resource.unmatchedInstanceIds = evidenceIds(resource.unmatchedInstanceIds.ids);
    row.protection = assessProtection(row, details);
  }
  return details;
}

function generateFixtures() {
  const subscriptions = [
    { id: "00000000-0000-4000-8000-000000000001", name: "Demo - Retail", businessContext: { business_unit: "Retail", environment: "Production" } },
    { id: "00000000-0000-4000-8000-000000000002", name: "Demo - Platform", businessContext: { business_unit: "Platform", environment: "Production" } },
    { id: "00000000-0000-4000-8000-000000000003", name: "Demo - Sandbox", businessContext: { business_unit: null, environment: "Development" } },
  ];
  const locations = [
    { id: "westeurope", name: "West Europe" },
    { id: "eastus", name: "East US" },
  ];
  const metadata = {
    referenceData: {},
    businessContext: { fields: { business_unit: "Business Unit", environment: "Environment" } },
  };
  const dates = Array.from({ length: 30 }, (_, index) =>
    new Date(Date.UTC(2026, 0, index + 1)).toISOString().slice(0, 10)
  );
  const groups = [];
  const reservations = [];
  const resources = [];
  for (const [subscriptionIndex, subscription] of subscriptions.entries()) {
    for (const [locationIndex, location] of locations.entries()) {
      const resourceGroup = `rg-demo-${subscriptionIndex + 1}-${location.id}`;
      const groupName = `crg-demo-${subscriptionIndex + 1}-${location.id}`;
      const groupId = `/subscriptions/${subscription.id}/resourcegroups/${resourceGroup}/providers/microsoft.compute/capacityreservationgroups/${groupName}`;
      const common = {
        subscriptionId: subscription.id, subscriptionName: subscription.name,
        resourceGroup, location: location.id, locationDisplayName: location.name,
        businessContext: { ...subscription.businessContext },
      };
      const constrained = (subscriptionIndex + locationIndex) % 2 === 1;
      groups.push({
        ...common, id: groupId, name: groupName,
        resourceType: "microsoft.compute/capacityreservationgroups",
        deploymentType: locationIndex === 0 ? "Zonal" : "Regional", resourceExists: true,
      });
      for (let index = 0; index < 4; index += 1) {
        const name = `cr-demo-${index + 1}`;
        const deleted = index === 3;
        const seed = (subscriptionIndex * locations.length + locationIndex) * 3 + (deleted ? 0 : index);
        const unusedHours = dates.map((_, day) => unusedHoursForDay(day, seed, deleted));
        const hourlyRate = [0.125, 0.25, 0.5, 0.25][index];
        const unusedCost = unusedHours.map((hours) => hours * hourlyRate);
        const pricingModel = index === 0 ? "OnDemand" : index === 1 ? "Reservation" : "SavingsPlan";
        const pricingModelUsage = {
          [pricingModel]: {
            unusedHours: [...unusedHours],
            unusedCost: [...unusedCost],
          },
        };
        for (const [prefix, days] of [["lastDay", 1], ["last7Days", 7], ["last30Days", 30]]) {
          pricingModelUsage[pricingModel][`${prefix}UnusedHours`] = unusedHours.slice(-days).reduce((sum, value) => sum + value, 0);
          pricingModelUsage[pricingModel][`${prefix}UnusedCost`] = unusedCost.slice(-days).reduce((sum, value) => sum + value, 0);
        }
        const rolling = {};
        for (const [prefix, days] of [["lastDay", 1], ["last7Days", 7], ["last30Days", 30]]) {
          rolling[`${prefix}UnusedHours`] = unusedHours.slice(-days).reduce((sum, value) => sum + value, 0);
          rolling[`${prefix}UnusedCost`] = unusedCost.slice(-days).reduce((sum, value) => sum + value, 0);
        }
        reservations.push({
          ...common, id: `${groupId}/capacityreservations/${name}`, name,
          resourceType: "microsoft.compute/capacityreservationgroups/capacityreservations",
          capacityReservationGroupId: groupId, capacityReservationGroupName: groupName,
          logicalZone: !deleted && locationIndex === 0 ? String(index + 1) : null,
          physicalZone: !deleted && locationIndex === 0 ? String((index + subscriptionIndex + 1) % 3 + 1) : null,
          vmSize: deleted ? null : ["Standard_D2s_v5", "Standard_D4s_v5", "Standard_E4s_v5"][index],
          reservedQuantity: deleted ? null : index === 0 ? (constrained ? 1 : 2) : index === 1 ? (constrained ? 0 : 1) : 1,
          resourceExists: !deleted,
          unusedHours, unusedCost, pricingModelUsage, ...rolling,
        });
      }
      for (let index = 0; index < 7; index += 1) {
        const name = `vm-demo-${subscriptionIndex + 1}-${location.id}-${index + 1}`;
        const associated = index !== 6;
        const reservationIndex = [0, 1, 2, 0, 2, 1, 0][index];
        const reservation = reservations[reservations.length - 4 + reservationIndex];
        const requirement = index === 4
          ? { vmSkuSupport: { status: "Unknown", reason: "Synthetic SKU reference is unavailable for this VM." } }
          : index === 5
            ? { regularPriority: { status: "Failed", observedValue: "Spot" } }
            : { hibernation: { status: "Passed", observedValue: "Disabled (assumed)", reason: "The optional VM hibernation capability property was omitted; treated as disabled under the reporting policy." } };
        const decision = ["required", "required", "required", "not_required", null, "not_required", null][index];
        resources.push({
          ...common, id: `/subscriptions/${subscription.id}/resourcegroups/${resourceGroup}/providers/microsoft.compute/virtualmachines/${name}`,
          resourceType: "microsoft.compute/virtualmachines", name,
          vmSize: reservation.vmSize, logicalZones: reservation.logicalZone ? [reservation.logicalZone] : [],
          physicalZones: reservation.physicalZone ? [reservation.physicalZone] : [],
          typeDetails: { isVmssFlexible: index === 2 },
          capacityReservationGroupId: associated ? groupId : null,
          capacityReservationGroupName: associated ? groupName : null,
          ...prerequisites(RESOURCE_TYPES[0], requirement),
          odcrCoverage: coverageDecision(decision, decision === "required" ? ["high", "medium", "low"][index] : null),
        });
      }
      const logicalZones = locationIndex === 0 ? ["1", "2", "3"] : [];
      const aggregate = {
        ...common, logicalZones,
        physicalZones: logicalZones.map((zone) => String((Number(zone) + subscriptionIndex) % 3 + 1)),
        vmSize: "Standard_D4s_v5",
      };
      const vmssName = `vmss-demo-${subscriptionIndex + 1}-${location.id}`;
      const vmssAssociated = subscriptionIndex !== 1;
      resources.push({
        ...aggregate,
        id: `/subscriptions/${subscription.id}/resourcegroups/${resourceGroup}/providers/microsoft.compute/virtualmachinescalesets/${vmssName}`,
        resourceType: "microsoft.compute/virtualmachinescalesets", name: vmssName,
        capacityReservationGroupId: vmssAssociated ? groupId : null,
        capacityReservationGroupName: vmssAssociated ? groupName : null,
        typeDetails: {},
        ...aggregatePrerequisites(RESOURCE_TYPES[1], subscriptionIndex * locations.length + locationIndex),
        odcrCoverage: coverageDecision(["required", "not_required", null][subscriptionIndex], subscriptionIndex === 0 ? "high" : null),
      });

      const clusterName = `aks-demo-${subscriptionIndex + 1}-${location.id}`;
      const clusterId = `/subscriptions/${subscription.id}/resourcegroups/${resourceGroup}/providers/microsoft.containerservice/managedclusters/${clusterName}`;
      const poolName = locationIndex === 0 ? "system" : "user";
      const scenario = subscriptionIndex * locations.length + locationIndex;
      const poolAssociated = ![1, 5].includes(scenario);
      const typeDetails = {
        clusterId, clusterName, nodeResourceGroup: `rg-nodes-demo-${subscriptionIndex + 1}-${location.id}`,
      };
      resources.push({
        ...aggregate, id: `${clusterId}/agentpools/${poolName}`,
        resourceType: "microsoft.containerservice/managedclusters/agentpools", name: poolName,
        capacityReservationGroupId: poolAssociated ? groupId : null,
        capacityReservationGroupName: poolAssociated ? groupName : null,
        typeDetails, ...aggregatePrerequisites(RESOURCE_TYPES[2], scenario),
        odcrCoverage: coverageDecision(locationIndex === 0 ? "required" : null, locationIndex === 0 ? "medium" : null),
      });
    }
  }
  const protectionDetails = buildProtectionDetails(resources, groups, reservations);
  return {
    referenceTime: REFERENCE_TIME, subscriptions, locations,
    coverage: {
      metadata: { ...metadata, schemaVersion: 5, odcrRequirements: { definitions: REQUIREMENTS } },
      count: resources.length, value: resources, protectionDetails,
    },
    usage: {
      schemaVersion: 2,
      metadata: {
        ...metadata, schemaVersion: 1,
        usage: {
          currency: "USD",
          dates,
          coverageStart: dates[0],
          coverageEnd: dates.at(-1),
          finalizationLagDays: 1,
          isAvailable: true,
          pricingModelBreakdown: {
            isAvailable: true,
            values: ["OnDemand", "Reservation", "SavingsPlan"],
          },
        },
      },
      capacityReservationGroups: groups, capacityReservations: reservations,
    },
  };
}

if (require.main === module) {
  if (process.argv.length !== 3) throw new Error("Usage: node generate-fixtures.js <output.json>");
  fs.writeFileSync(process.argv[2], `${JSON.stringify(generateFixtures(), null, 2)}\n`);
}

module.exports = { generateFixtures, assessProtection };
