const COVERAGE_PREREQUISITE_STATUSES = Object.freeze(["Supported", "Unsupported", "Unknown"]);
const COVERAGE_REQUIRED_PRIORITIES = Object.freeze(["high", "medium", "low"]);
const COVERAGE_REQUIRED_CATEGORY_VALUES = Object.freeze([
  ...COVERAGE_REQUIRED_PRIORITIES.map((priority) => `required:${priority}`),
  "required:undefined",
]);
const COVERAGE_REQUIREMENT_KEYS = Object.freeze([
  "regularPriority", "dedicatedHost", "availabilitySet", "proximityPlacementGroup",
  "ultraDisk", "legacyVMNVA", "vmssPlacementModel", "vmSkuSupport", "hibernation",
]);
const COVERAGE_PREREQUISITE_RESOURCE_TYPES = Object.freeze([
  "microsoft.compute/virtualmachines",
  "microsoft.compute/virtualmachinescalesets",
  "microsoft.containerservice/managedclusters/agentpools",
]);
const COVERAGE_BACKING_STATUSES = Object.freeze([
  { value: "not_protected", label: "Not backed", tone: "err", color: "#f85149" },
  { value: "partially_protected", label: "Partially backed", tone: "warn", color: "#d29922" },
  { value: "protected", label: "Fully backed", tone: "ok", color: "#3fb950" },
  { value: "unknown", label: "Unknown", tone: "warn", color: "#d29922" },
  { value: "no_current_instances", label: "No current instances", tone: "muted", color: "#8b949e" },
]);

function coverageBackingStatus(row) {
  const status = COVERAGE_BACKING_STATUSES.find((item) => item.value === row?.protection?.status);
  if (!status) throw new Error("ODCR protection contract error: invalid protection status");
  return status;
}

function validateCoverageProtection(data) {
  const defect = (message) => { throw new Error(`ODCR protection contract error: ${message}`); };
  const object = (value) => value && typeof value === "object" && !Array.isArray(value);
  const normalized = (id) => typeof id === "string" && id.startsWith("/subscriptions/")
    && id === id.trim().replace(/\/+$/, "").toLowerCase();
  const prefix = "/subscriptions/[^/]+/resourcegroups/[^/]+/providers/";
  const kinds = {
    resources: "(?:microsoft.compute/(?:virtualmachines|virtualmachinescalesets)/[^/]+|microsoft.containerservice/managedclusters/[^/]+/agentpools/[^/]+)",
    models: "microsoft.compute/virtualmachinescalesets/[^/]+",
    instances: "microsoft.compute/(?:virtualmachines/[^/]+|virtualmachinescalesets/[^/]+/virtualmachines/[^/]+)",
    capacityReservationGroups: "microsoft.compute/capacityreservationgroups/[^/]+",
    capacityReservations: "microsoft.compute/capacityreservationgroups/[^/]+/capacityreservations/[^/]+",
  };
  const kindPatterns = Object.fromEntries(Object.entries(kinds).map(([key, value]) =>
    [key, new RegExp(`^${prefix}${value}$`)]));
  const count = (value) => value === null || Number.isSafeInteger(value) && value >= 0;
  const details = data.protectionDetails;
  if (data.metadata?.schemaVersion !== 5 || !object(details) || !Array.isArray(data.value)
      || data.count !== data.value.length) defect("invalid schema-5 envelope");
  const maps = ["resources", "models", "instances", "capacityReservationGroups", "capacityReservations"];
  if (Object.keys(details).length !== maps.length) defect("expected exactly five evidence maps");
  for (const map of maps) if (!object(details[map])) defect(`missing ${map} map`);
  const issues = (record) => {
    if (!Array.isArray(record.issues) || record.issues.some((issue) =>
      !object(issue) || Object.keys(issue).length !== 4 || typeof issue.code !== "string" || !issue.code
      || !(issue.field === null || typeof issue.field === "string")
      || typeof issue.message !== "string" || !Array.isArray(issue.relatedIds)
      || issue.relatedIds.some((id) => !normalized(id)))) defect("invalid evidence issues");
  };
  const ids = (evidence, target = null) => {
    if (!object(evidence) || !["complete", "incomplete", "unavailable", "invalid"].includes(evidence.state)
        || !Array.isArray(evidence.ids) || evidence.ids.some((id) => !normalized(id))
        || new Set(evidence.ids).size !== evidence.ids.length
        || [...evidence.ids].sort().some((id, index) => id !== evidence.ids[index])
        || evidence.state === "unavailable" && evidence.ids.length) defect("invalid EvidenceIds");
    const pattern = kindPatterns[target || "instances"];
    if (evidence.ids.some((id) => !pattern.test(id))) defect("invalid evidence ID kind");
    if (target && evidence.ids.some((id) => !Object.hasOwn(details[target], id))) defect(`unresolved ${target} reference`);
  };
  const association = (value) => {
    if (!object(value) || !["configured", "not_configured", "unknown"].includes(value.status)
        || value.status === "unknown" && (typeof value.reason !== "string" || !value.reason)) {
      defect("invalid configured association");
    }
  };
  const reference = (record, field, target) => {
    if (record[field] !== null && (!normalized(record[field])
        || !Object.hasOwn(details[target], record[field]))) defect(`unresolved ${field}`);
  };
  const retired = ["reservationStatus", "matchingCapacityReservationId", "matchingCapacityReservationName",
    "reservationCapacity", "reservationAssociatedCount", "reservationAllocatedCount",
    "isCapacityReservationAllocated", "powerState", "desiredInstanceCount"];
  const noRetiredFields = (value) => {
    if (!value || typeof value !== "object") return;
    for (const [key, child] of Object.entries(value)) {
      if (retired.includes(key)) defect("retired Coverage field");
      noRetiredFields(child);
    }
  };
  noRetiredFields(data);
  for (const map of maps) {
    for (const [id, record] of Object.entries(details[map])) {
      if (!normalized(id) || !kindPatterns[map].test(id) || !object(record)
          || record.id !== id) defect("invalid record ID");
      issues(record);
      if (map !== "resources" && !["available", "unavailable", "invalid"].includes(record.sourceState)) defect("invalid source state");
      if (map === "resources") {
        ids(record.modelIds, "models");
        ids(record.instanceIds, "instances");
        ids(record.matchingReservationIds, "capacityReservations");
        ids(record.unmatchedInstanceIds, "instances");
        for (const [target, field] of [["models", "modelIds"], ["instances", "instanceIds"]]) {
          if (record[field].ids.some((childId) => !object(details[target][childId])
              || details[target][childId].ownerResourceId !== null
                && details[target][childId].ownerResourceId !== id)) defect("conflicting resource ownership");
        }
        if (record.unmatchedInstanceIds.ids.some((id) => !record.instanceIds.ids.includes(id))) defect("unmatched instance outside resource");
        if (!object(record.contributions)) defect("missing contributions");
        if (record.matchingReservationIds.ids.some((id) => !Object.hasOwn(record.contributions, id))) defect("missing contribution");
        for (const [reservationId, contribution] of Object.entries(record.contributions)) {
          if (!record.matchingReservationIds.ids.includes(reservationId)
              || !object(contribution) || Object.keys(contribution).length !== 3
              || !["currentInstanceCount", "otherAssociatedInstanceCount", "backedInstanceCount"]
                .every((key) => Object.hasOwn(contribution, key) && count(contribution[key]))
              || contribution.backedInstanceCount !== null && contribution.currentInstanceCount !== null
                && contribution.backedInstanceCount > contribution.currentInstanceCount) defect("invalid contribution");
        }
      } else if (map === "models" || map === "instances") {
        reference(record, "ownerResourceId", "resources");
        reference(record, "capacityReservationGroupId", "capacityReservationGroups");
        association(record.configuredAssociation);
        if (map === "models") {
          ids(record.instanceIds, "instances");
          if (record.instanceIds.ids.some((instanceId) => !object(details.instances[instanceId])
              || details.instances[instanceId].modelId !== id)) defect("conflicting instance model");
        } else {
          reference(record, "modelId", "models");
          if (!Object.hasOwn(record, "latestModelApplied")) defect("missing model application evidence");
        }
      } else if (map === "capacityReservationGroups") {
        ids(record.reservationIds, "capacityReservations");
      } else {
        reference(record, "capacityReservationGroupId", "capacityReservationGroups");
        ids(record.associatedInstanceIds);
        ids(record.allocatedInstanceIds);
        if (!["available", "unavailable", "invalid"].includes(record.currentCapacityState)
            || !count(record.currentCapacity) || !count(record.assessedCapacity)
            || !count(record.configuredCapacity)) defect("invalid capacity evidence");
        if (record.currentCapacityState === "available"
            ? record.currentCapacity === null || record.assessedCapacity !== record.currentCapacity
            : record.currentCapacity !== null || record.currentCapacityState === "invalid" && record.assessedCapacity !== null
              || record.currentCapacityState === "unavailable"
                && record.assessedCapacity !== (record.sourceState === "available" ? 0 : null)) defect("inconsistent capacity evidence");
      }
    }
  }
  const resourceIds = new Set();
  for (const row of data.value) {
    if (!normalized(row.id) || !Object.hasOwn(details.resources, row.id)) defect("missing resource details");
    if (resourceIds.has(row.id)) defect("duplicate canonical resource");
    resourceIds.add(row.id);
    association(row.configuredAssociation);
    const status = coverageBackingStatus(row).value;
    const protection = row.protection;
    const n = protection.currentInstanceCount;
    const p = protection.backedInstanceCount;
    if (typeof protection.reason !== "string" || !protection.reason
        || !Object.hasOwn(protection, "currentInstanceCount") || !count(n)
        || !Object.hasOwn(protection, "backedInstanceCount") || !count(p)
        || n !== null && p !== null && p > n
        || status === "unknown" && p !== null
        || status !== "unknown" && (n === null || p === null)
        || status === "protected" && !(n > 0 && p === n)
        || status === "partially_protected" && !(p > 0 && p < n)
        || status === "not_protected" && !(n > 0 && p === 0)
        || status === "no_current_instances" && !(n === 0 && p === 0)
        || row.resourceType === COVERAGE_PREREQUISITE_RESOURCE_TYPES[0]
          && (n !== 1 || ["partially_protected", "no_current_instances"].includes(status))) defect("inconsistent protection counts");
  }
  return details;
}

const COVERAGE_VALIDATED_PREREQUISITES = Symbol("validatedPrerequisites");
const COVERAGE_VALIDATED_DEFINITIONS = Symbol("validatedDefinitions");

function coveragePrerequisiteDefinitions(metadata) {
  if (metadata?.[COVERAGE_VALIDATED_DEFINITIONS]) {
    return metadata[COVERAGE_VALIDATED_DEFINITIONS];
  }
  const defect = (message) => {
    throw new Error(`ODCR prerequisite contract error: ${message}`);
  };
  const contract = metadata && metadata.odcrRequirements;
  const definitions = contract && contract.definitions;
  if (!contract || Object.hasOwn(contract, "defaultStatus")
      || Object.hasOwn(contract, "defaultStatusByResourceType")
      || !Array.isArray(definitions) || definitions.length !== COVERAGE_REQUIREMENT_KEYS.length) {
    return defect("expected nine definitions with explicit applicability and no defaults");
  }
  for (const [index, key] of COVERAGE_REQUIREMENT_KEYS.entries()) {
    const definition = definitions[index];
    if (!definition || definition.key !== key) return defect("invalid definition order or keys");
    const expectedTypes = key === "availabilitySet" || key === "hibernation"
      ? COVERAGE_PREREQUISITE_RESOURCE_TYPES.slice(0, 1)
      : key === "vmssPlacementModel" ? COVERAGE_PREREQUISITE_RESOURCE_TYPES.slice(1)
        : COVERAGE_PREREQUISITE_RESOURCE_TYPES;
    const declared = definition.applicableResourceTypes;
    if (!Array.isArray(declared) || declared.length !== expectedTypes.length
        || new Set(declared).size !== declared.length
        || expectedTypes.some((value) => !declared.includes(value))) {
      return defect(`invalid applicability for ${key}`);
    }
  }
  return definitions;
}

function coverageReportPrerequisites(row, metadata) {
  const defect = (message) => {
    throw new Error(`ODCR prerequisite contract error: ${message}`);
  };
  if (!row) return defect("missing resource");
  const type = row.resourceType;
  if (!COVERAGE_PREREQUISITE_RESOURCE_TYPES.includes(type)) {
    return defect("unrecognized resource type");
  }
  const prepared = row[COVERAGE_VALIDATED_PREREQUISITES];
  if (prepared && prepared.metadata === metadata && prepared.type === type
      && prepared.results === row.odcrRequirements
      && prepared.status === row.odcrSupportabilityStatus) return prepared.value;
  if (row.odcrRequirements === null && row.odcrSupportabilityStatus === null) {
    return { status: null, requirements: null };
  }
  const definitions = coveragePrerequisiteDefinitions(metadata);
  const results = row.odcrRequirements;
  if (!Array.isArray(results) || results.length !== definitions.length) {
    return defect("missing or unexpected results; expected nine explicit results");
  }
  const requirements = definitions.map((definition, index) => {
    const result = results[index];
    if (!result || result.key !== definition.key) {
      return defect("missing, duplicate, unexpected or out-of-order result keys");
    }
    if (!["Passed", "Failed", "Unknown", "Not applicable"].includes(result.status)) {
      return defect(`invalid status for ${result.key}`);
    }
    const applicable = definition.applicableResourceTypes.includes(type);
    if (applicable === (result.status === "Not applicable")) {
      return defect(`result inconsistent with applicability for ${result.key}`);
    }
    return {
      ...definition, ...result,
      reason: result.reason || (result.status === "Failed" ? definition.failureReason : null),
    };
  }).filter((result) => result.status !== "Not applicable");
  const status = requirements.some((result) => result.status === "Failed") ? "Unsupported"
    : requirements.some((result) => result.status === "Unknown") ? "Unknown" : "Supported";
  if (row.odcrSupportabilityStatus !== status) {
    return defect("overall status is inconsistent with explicit results");
  }
  return { status, requirements };
}

function prepareCoveragePrerequisites(rows, metadata) {
  // Own immutable prerequisite inputs for this response, not mutable caller identities.
  const freeze = (value) => {
    if (value && typeof value === "object") {
      Object.values(value).forEach(freeze);
      Object.freeze(value);
    }
    return value;
  };
  const shared = JSON.parse(JSON.stringify(metadata));
  const definitions = coveragePrerequisiteDefinitions(shared);
  Object.defineProperty(shared, COVERAGE_VALIDATED_DEFINITIONS, { value: definitions });
  freeze(shared);
  const preparedRows = rows.map((source) => {
    const row = { ...source, odcrRequirements: freeze(
      source.odcrRequirements === undefined ? undefined
        : JSON.parse(JSON.stringify(source.odcrRequirements))
    ) };
    const resolved = coverageReportPrerequisites(row, shared);
    const value = freeze({
      ...resolved,
      statuses: row.odcrRequirements === null ? null : Object.fromEntries(
        row.odcrRequirements.map((result) => [result.key, result.status])
      ),
    });
    row[COVERAGE_VALIDATED_PREREQUISITES] = Object.freeze({
      metadata: shared, type: row.resourceType, results: row.odcrRequirements,
      status: row.odcrSupportabilityStatus, value,
    });
    return row;
  });
  return { rows: preparedRows, metadata: shared };
}

function coverageReportCategoryKey(row) {
  const coverage = row && row.odcrCoverage;
  if (!coverage || !coverage.decision) return "unmarked";
  if (coverage.decision !== "required") return coverage.decision;
  return COVERAGE_REQUIRED_PRIORITIES.includes(coverage.priority)
    ? `required:${coverage.priority}`
    : "required:undefined";
}

function coverageReportCategoryValues(unmarkedOwner = "required") {
  const required = [...COVERAGE_REQUIRED_CATEGORY_VALUES];
  const notRequired = ["not_required"];
  (unmarkedOwner === "not_required" ? notRequired : required).push("unmarked");
  return { required, notRequired };
}

function coverageReportBlockPopulation(rows, block, unmarkedOwner = "required") {
  const categories = coverageReportCategoryValues(unmarkedOwner);
  const ownedCategories = new Set(block === "not_required" ? categories.notRequired : categories.required);
  return rows.filter((row) => ownedCategories.has(coverageReportCategoryKey(row)));
}

function coverageReportAssociation(row) {
  const status = row?.configuredAssociation?.status;
  if (!["configured", "not_configured", "unknown"].includes(status)) {
    throw new Error("ODCR protection contract error: invalid configured association");
  }
  return status;
}

function coverageReportRequirementStatus(row, requirementKey, metadata) {
  const { requirements, statuses } = coverageReportPrerequisites(row, metadata);
  if (requirements === null) return null;
  if (!COVERAGE_REQUIREMENT_KEYS.includes(requirementKey)) {
    throw new Error(`ODCR prerequisite contract error: unexpected requirement ${requirementKey}`);
  }
  return statuses ? statuses[requirementKey]
    : row.odcrRequirements.find((result) => result.key === requirementKey).status;
}

function coverageReportPercentage(numerator, denominator) {
  return denominator ? numerator * 100 / denominator : null;
}

function coverageReportCount(rows, predicate) {
  return rows.filter(predicate).length;
}

function coverageReportGroups(rows, groupBy, groupDescriptor) {
  if (groupBy === "none") {
    return [{ key: "total", label: "Total", missing: false, rows: [...rows] }];
  }
  const groups = new Map();
  for (const row of rows) {
    const descriptor = groupDescriptor(row, groupBy);
    const group = groups.get(descriptor.key) || { ...descriptor, rows: [] };
    group.rows.push(row);
    groups.set(descriptor.key, group);
  }
  return [...groups.values()].sort((left, right) => {
    if (left.missing !== right.missing) return left.missing ? 1 : -1;
    return left.label.localeCompare(right.label, undefined, { sensitivity: "base", numeric: true });
  });
}

function buildCoverageMarkingRows(groups) {
  return groups.map((group) => {
    const marked = coverageReportCount(group.rows, (row) =>
      ["required", "not_required"].includes(row && row.odcrCoverage && row.odcrCoverage.decision)
    );
    return {
      key: group.key,
      label: group.label,
      missing: group.missing,
      referenceCount: group.rows.length,
      markedReferenceCount: marked,
      markedPercent: coverageReportPercentage(marked, group.rows.length),
    };
  }).sort((left, right) =>
    (right.markedPercent ?? -1) - (left.markedPercent ?? -1)
      || left.label.localeCompare(right.label)
  );
}

function buildCoverageAssociationRows(groups) {
  return groups.map((group) => {
    const evaluated = coverageReportCount(group.rows, (row) => coverageReportAssociation(row) !== "unknown");
    const assigned = coverageReportCount(group.rows, (row) =>
      coverageReportAssociation(row) === "configured"
    );
    return {
      key: group.key,
      label: group.label,
      missing: group.missing,
      referenceCount: group.rows.length,
      evaluatedReferenceCount: evaluated,
      notEvaluatedReferenceCount: group.rows.length - evaluated,
      assignedReferenceCount: assigned,
      assignedPercent: coverageReportPercentage(assigned, group.rows.length),
    };
  });
}

function buildCoverageUnassociationRows(groups) {
  return groups.map((group) => {
    const evaluated = coverageReportCount(group.rows, (row) => coverageReportAssociation(row) !== "unknown");
    const unassociated = coverageReportCount(group.rows, (row) =>
      coverageReportAssociation(row) === "not_configured"
    );
    return {
      key: group.key,
      label: group.label,
      missing: group.missing,
      referenceCount: group.rows.length,
      evaluatedReferenceCount: evaluated,
      notEvaluatedReferenceCount: group.rows.length - evaluated,
      unassociatedReferenceCount: unassociated,
      unassociatedPercent: coverageReportPercentage(unassociated, group.rows.length),
    };
  });
}

function buildCoverageDetails(rows) {
  const statuses = new Set(rows.map((row) => coverageBackingStatus(row).value));
  return [...statuses].map((status) => {
    const count = coverageReportCount(rows, (row) =>
      row.protection.status === status
    );
    return {
      key: status,
      label: COVERAGE_BACKING_STATUSES.find((item) => item.value === status).label,
      referenceCount: count,
      percent: coverageReportPercentage(count, rows.length),
    };
  }).sort((left, right) =>
    right.referenceCount - left.referenceCount || left.label.localeCompare(right.label)
  );
}

function buildCoveragePrerequisiteRows(groups) {
  return groups.map((group) => {
    const evaluated = coverageReportCount(group.rows, (row) => row.odcrSupportabilityStatus != null);
    const statuses = {};
    for (const status of COVERAGE_PREREQUISITE_STATUSES) {
      const count = coverageReportCount(group.rows, (row) =>
        row.odcrSupportabilityStatus === status
      );
      statuses[status] = {
        referenceCount: count,
        percent: coverageReportPercentage(count, evaluated),
      };
    }
    return {
      key: group.key,
      label: group.label,
      missing: group.missing,
      referenceCount: group.rows.length,
      evaluatedReferenceCount: evaluated,
      notEvaluatedReferenceCount: group.rows.length - evaluated,
      unsupportedOrUnknownCount:
        statuses.Unsupported.referenceCount + statuses.Unknown.referenceCount,
      fullySupported: evaluated === group.rows.length
        && statuses.Unsupported.referenceCount === 0 && statuses.Unknown.referenceCount === 0,
      statuses,
    };
  }).sort((left, right) =>
    right.statuses.Unsupported.referenceCount - left.statuses.Unsupported.referenceCount
      || right.statuses.Unknown.referenceCount - left.statuses.Unknown.referenceCount
      || left.label.localeCompare(right.label)
  );
}

function buildCoveragePrerequisiteIssues(rows, metadata) {
  const definitions = metadata && metadata.odcrRequirements && metadata.odcrRequirements.definitions || [];
  const counts = Object.fromEntries(definitions.map((definition) => [definition.key, 0]));
  for (const row of rows) {
    const { requirements } = coverageReportPrerequisites(row, metadata);
    for (const result of requirements || []) {
      if (result.status === "Failed" || result.status === "Unknown") counts[result.key]++;
    }
  }
  return definitions.map((definition) => {
    return {
      key: definition.key,
      label: definition.label || definition.key,
      referenceCount: counts[definition.key],
    };
  }).filter((row) => row.referenceCount > 0).sort((left, right) =>
    right.referenceCount - left.referenceCount || left.label.localeCompare(right.label)
  );
}

function buildCoverageReportViewModel({
  referenceRows = [],
  focusRows = referenceRows,
  visualPopulations = null,
  metadata = null,
  groupBy = "subscription",
  groupDescriptor,
}) {
  referenceRows.forEach((row) => coverageReportPrerequisites(row, metadata));
  if (groupBy !== "none" && typeof groupDescriptor !== "function") {
    throw new Error("Coverage report grouping requires a group descriptor");
  }
  const populations = {
    marking: visualPopulations && visualPopulations.marking || referenceRows,
    coverage: visualPopulations && visualPopulations.coverage || referenceRows,
    unassociation: visualPopulations && visualPopulations.unassociation || referenceRows,
    coverageDetails: visualPopulations && visualPopulations.coverageDetails || referenceRows,
    prerequisites: visualPopulations && visualPopulations.prerequisites || referenceRows,
    prerequisiteIssues: visualPopulations && visualPopulations.prerequisiteIssues || referenceRows,
  };
  for (const rows of Object.values(populations)) {
    rows.forEach((row) => coverageReportPrerequisites(row, metadata));
  }
  const markingGroups = coverageReportGroups(populations.marking, groupBy, groupDescriptor);
  const coverageGroups = coverageReportGroups(populations.coverage, groupBy, groupDescriptor);
  const unassociationGroups = coverageReportGroups(populations.unassociation, groupBy, groupDescriptor);
  const prerequisiteGroups = coverageReportGroups(populations.prerequisites, groupBy, groupDescriptor);
  return Object.freeze({
    referenceCount: referenceRows.length,
    focusedCount: focusRows.length,
    marking: Object.freeze({
      rows: buildCoverageMarkingRows(markingGroups),
      total: buildCoverageMarkingRows([{
        key: "total",
        label: "Total",
        missing: false,
        rows: populations.marking,
      }])[0],
      populationCount: populations.marking.length,
    }),
    coverage: Object.freeze({
      rows: buildCoverageAssociationRows(coverageGroups),
      total: buildCoverageAssociationRows([{
        key: "total",
        label: "Total",
        missing: false,
        rows: populations.coverage,
      }])[0],
      populationCount: populations.coverage.length,
    }),
    unassociation: Object.freeze({
      rows: buildCoverageUnassociationRows(unassociationGroups),
      total: buildCoverageUnassociationRows([{
        key: "total",
        label: "Total",
        missing: false,
        rows: populations.unassociation,
      }])[0],
      populationCount: populations.unassociation.length,
    }),
    coverageDetails: Object.freeze({
      rows: buildCoverageDetails(populations.coverageDetails),
      populationCount: populations.coverageDetails.length,
    }),
    prerequisites: Object.freeze({
      statuses: COVERAGE_PREREQUISITE_STATUSES,
      rows: buildCoveragePrerequisiteRows(prerequisiteGroups),
      total: buildCoveragePrerequisiteRows([
        { key: "total", label: "Total", missing: false, rows: populations.prerequisites },
      ])[0],
      populationCount: populations.prerequisites.length,
    }),
    prerequisiteIssues: Object.freeze({
      rows: buildCoveragePrerequisiteIssues(
        populations.prerequisiteIssues,
        metadata,
      ),
      populationCount: populations.prerequisiteIssues.length,
    }),
  });
}

function createCoverageReportFacetMatchers({ groupDescriptor, metadata }) {
  return {
    dimension: (row, value) => groupDescriptor(row).key === value,
    coverageCategory: (row, value) => coverageReportCategoryKey(row) === value,
    marking: (row, value) => {
      const marked = coverageReportCategoryKey(row) !== "unmarked";
      return value === "marked" ? marked : value === "unmarked" && !marked;
    },
    association: (row, value) => coverageReportAssociation(row) === value,
    protection: (row, value) => coverageBackingStatus(row).value === value,
    prerequisiteStatus: (row, value) =>
      coverageReportPrerequisites(row, metadata).status === (value === "not_evaluated" ? null : value),
    prerequisiteIssue: (row, value) => ["Failed", "Unknown"].includes(
      coverageReportRequirementStatus(row, value, metadata)
    ),
  };
}
