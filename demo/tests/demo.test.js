const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { once } = require("node:events");
const { spawnSync } = require("node:child_process");
const { generateFixtures, assessProtection } = require("../generate-fixtures");
const { buildDemo, validatePackage, validateCoverage } = require("../package");
const { createPreviewServer } = require("../serve");

const ROOT = path.resolve(__dirname, "..", "..");

function harness({ loadData, storage, fetch: fetchOverride } = {}) {
  const entries = new Map();
  const localStorage = storage || {
    getItem: (key) => entries.get(key) ?? null,
    setItem: (key, value) => entries.set(key, value),
    removeItem: (key) => entries.delete(key),
  };
  const errors = [];
  const context = vm.createContext({
    URL, Response, AbortController, DOMException, structuredClone, setTimeout, clearTimeout,
    document: { currentScript: { src: "http://localhost/az-capa/js/shared/transport.js" } },
    window: { localStorage },
    console: { ...console, error: (...args) => errors.push(args) },
    fetch: fetchOverride || (async () => { throw new Error("Unexpected network request"); }),
  });
  const load = (relative) => vm.runInContext(fs.readFileSync(path.join(ROOT, relative), "utf8"), context);
  load("demo\\transport.js");
  context.testOptions = {
    loadData: loadData || (async () => generateFixtures()),
    getStorage: () => localStorage,
    referenceTime: "2026-12-03T12:00:00.000Z",
    storagePrefix: "az-capacity.demo.v1.test",
  };
  const transport = vm.runInContext("createDemoTransport(testOptions)", context);
  const send = async (url, body, method = "POST") => {
    const response = await transport.send(url, { method, body: JSON.stringify(body) });
    return { status: response.status, body: await response.json() };
  };
  return { context, entries, errors, transport, send, load, localStorage };
}

test("coherent fixtures feed the actual Coverage and Usage report models", async () => {
  const h = harness();
  h.load("web\\js\\shared\\business-context.js");
  h.load("web\\js\\features\\coverage-report-model.js");
  h.load("web\\js\\features\\odcr-usage-model.js");
  const coverage = (await h.send("/api/odcr/coverage", {})).body;
  const usage = (await h.send("/api/odcr_usage/list", {})).body;
  assert.equal(coverage.count, 54);
  assert.deepEqual(usage.counts, { capacityReservationGroups: 6, capacityReservations: 24 });
  assert.equal(coverage.value.filter((row) => row.odcrCoverage?.decision === "required").length, 23);
  assert.equal(coverage.value.filter((row) => row.odcrSupportabilityStatus === "Unsupported").length, 10);
  assert.equal(coverage.value.filter((row) => row.odcrSupportabilityStatus === "Unknown").length, 10);
  assert.equal(usage.metadata.usage.coverageEnd, "2026-12-02");
  assert.equal(usage.metadata.usage.dates.length, 30);
  assert.equal(coverage.value[0].odcrCoverage.updatedAt, "2026-12-01T12:00:00.000Z");
  h.context.coverage = coverage;
  h.context.usage = usage;
  vm.runInContext("validateCoverageProtection(coverage)", h.context);
  const view = vm.runInContext(`buildCoverageReportViewModel({
    referenceRows: coverage.value, metadata: coverage.metadata, groupBy: "none"
  })`, h.context);
  assert.equal(view.referenceCount, 54);
  assert.equal(view.marking.total.markedReferenceCount, 37);
  assert.equal(view.coverage.total.evaluatedReferenceCount, 53);
  assert.equal(view.coverage.total.notEvaluatedReferenceCount, 1);
  assert.equal(view.coverage.total.assignedPercent,
    view.coverage.total.assignedReferenceCount * 100 / coverage.count);
  assert.equal(view.coverageDetails.populationCount, 54);
  assert.equal(view.coverageDetails.rows.reduce((total, row) => total + row.referenceCount, 0), 54);
  assert.equal(view.prerequisites.total.evaluatedReferenceCount, 54);
  assert.equal(view.prerequisites.total.notEvaluatedReferenceCount, 0);
  const models = vm.runInContext(`buildOdcrUsageModels(
    usage.capacityReservationGroups, usage.capacityReservations, usage.metadata
  )`, h.context);
  assert.equal(models.groupRows.length, 6);
  assert.equal(models.groupRows[0].reservationCount, 3);
  assert.equal(models.groupRows[0].last30DaysUnusedHours, 1102.25);
  assert.equal(models.groupRows[0].last30DaysUnusedCost, 350.8125);
  assert.equal(models.groupRows[0].last7DaysUnusedHours, 150);
  for (const record of Object.values(coverage.protectionDetails.resources)) {
    for (const id of record.matchingReservationIds.ids) {
      assert(usage.capacityReservations.some((reservation) => reservation.id === id));
    }
  }
});

test("mixed fixtures demonstrate aggregate types, zero scale, zones, warnings, and local filtering", async () => {
  const h = harness();
  for (const script of [
    "js/shared/http.js", "js/shared/resources.js", "js/shared/tables.js",
    "js/shared/business-context.js", "js/shared/report-model.js",
    "js/features/coverage-report-model.js", "js/features/vm-coverage.js",
  ]) h.load(path.join("web", script));
  const coverage = (await h.send("/api/odcr/coverage", {})).body;
  const vms = coverage.value.filter((row) => row.resourceType === "microsoft.compute/virtualmachines");
  const vmss = coverage.value.filter((row) => row.resourceType === "microsoft.compute/virtualmachinescalesets");
  const pools = coverage.value.filter((row) => row.resourceType === "microsoft.containerservice/managedclusters/agentpools");
  assert.deepEqual([vms.length, vmss.length, pools.length], [42, 6, 6]);
  assert.equal(new Set(coverage.value.map((row) => row.id)).size, coverage.count);
  for (const rows of [vmss, pools]) {
    assert(rows.some((row) => row.protection.status === "no_current_instances"));
    for (const row of rows) {
      for (const field of [
        "reservationStatus", "powerState",
        "reservationCapacity", "reservationAssociatedCount", "reservationAllocatedCount",
        "isCapacityReservationAllocated", "matchingCapacityReservationId", "matchingCapacityReservationName",
      ]) assert(!Object.hasOwn(row, field), `${row.name}: ${field} must be absent.`);
      assert(!Object.hasOwn(row.typeDetails, "desiredInstanceCount"));
    }
    assert.deepEqual(new Set(rows.map((row) => row.odcrSupportabilityStatus)),
      new Set(["Supported", "Unsupported", "Unknown"]));
    const zonal = rows.find((row) => row.location === "westeurope");
    assert.deepEqual(zonal.logicalZones, ["1", "2", "3"]);
    assert.deepEqual(zonal.physicalZones, ["2", "3", "1"]);
    assert(rows.some((row) => row.logicalZones.length === 0 && row.physicalZones.length === 0));
  }
  for (const row of pools) assert.equal(row.id, `${row.typeDetails.clusterId}/agentpools/${row.name}`);
  h.context.coverage = coverage;
  const result = JSON.parse(vm.runInContext(`JSON.stringify((() => {
    const feature = Object.defineProperties(createResourceActionsFeature(), Object.getOwnPropertyDescriptors(createVmCoverageFeature()));
    feature.scheduleCoverageReportCharts = () => {};
    feature.vmMetadata = coverage.metadata;
    feature.protectionDetails = coverage.protectionDetails;
    feature.vms = coverage.value;
    feature.syncVmBusinessContextFilters();
    feature.seedVmFilterOptions(feature.vms);
    const types = feature.vmFilters.find((filter) => filter.key === "resourceType");
    const filtered = types.options.map((type) => {
      types.selected = [type.value];
      feature.rebuildVmView();
      return { type: type.value, table: feature.filteredVms.length, report: feature.coverageReportView.referenceCount,
        notEvaluated: feature.coverageReportView.coverage.total.notEvaluatedReferenceCount
          + feature.coverageReportView.unassociation.total.notEvaluatedReferenceCount };
    });
    const warnings = coverage.value.filter((row) => row.typeDetails.clusterId)
      .map((row) => !!coverageCrgWarning(row, coverage.protectionDetails));
    return { filtered, warnings };
  })())`, h.context));
  assert.deepEqual(result.filtered.map((row) => [row.table, row.report]), [[42, 42], [6, 6], [6, 6]]);
  assert.deepEqual(result.filtered.map((row) => row.notEvaluated), [1, 0, 0],
    "Unknown configuration remains identified independently of the all-resource denominator.");
  assert.equal(result.warnings[0], true, "Desired/effective differences must remain visible for a fully backed pool.");
  assert.equal(pools[0].configuredAssociation.status, "not_configured");
  assert.equal(pools[0].protection.status, "protected");
  assert.equal(coverage.protectionDetails.resources[pools[0].id].modelIds.ids.length, 2);
  const partialVmss = vmss.find((row) =>
    coverage.protectionDetails.resources[row.id].instanceIds.state === "incomplete");
  assert(partialVmss, "Exercise genuine incomplete discovery rather than a configured-count mismatch.");
  assert.equal(partialVmss.protection.status, "unknown");
  assert.equal(partialVmss.protection.currentInstanceCount, null);
  assert(coverage.protectionDetails.resources[partialVmss.id].modelIds.ids.every((id) =>
    coverage.protectionDetails.models[id].instanceIds.state === "incomplete"));
});

test("schema-5 fixtures are exhaustive, applicable, ordered, and exercise every prerequisite status", () => {
  const { coverage } = generateFixtures();
  const keys = [
    "regularPriority", "dedicatedHost", "availabilitySet", "proximityPlacementGroup",
    "ultraDisk", "legacyVMNVA", "vmssPlacementModel", "vmSkuSupport", "hibernation",
  ];
  assert.equal(coverage.metadata.schemaVersion, 5);
  validateCoverage(coverage);
  assert.deepEqual(Object.keys(coverage.metadata.odcrRequirements), ["definitions"]);
  const definitions = coverage.metadata.odcrRequirements.definitions;
  assert.deepEqual(definitions.map((definition) => definition.key), keys);
  for (const row of coverage.value) {
    assert.deepEqual(row.odcrRequirements.map((result) => result.key), keys);
    const applicable = row.odcrRequirements.filter((result, index) => {
      const applies = definitions[index].applicableResourceTypes.includes(row.resourceType);
      assert.equal(result.status === "Not applicable", !applies);
      return applies;
    });
    assert.equal(applicable.length, row.resourceType.endsWith("/virtualmachines") ? 8 : 7);
    const expected = applicable.some((result) => result.status === "Failed") ? "Unsupported"
      : applicable.some((result) => result.status === "Unknown") ? "Unknown" : "Supported";
    assert.equal(row.odcrSupportabilityStatus, expected);
    if (expected === "Supported") {
      assert(applicable.some((result) => result.status === "Passed" && result.reason?.includes("omitted")));
    }
  }
});

test("shared backing results follow N/Q/O/P across models, zones and outside consumers", () => {
  const { coverage, usage } = generateFixtures();
  const details = coverage.protectionDetails;
  assert.deepEqual(new Set(coverage.value.map((row) => row.protection.status)),
    new Set(["protected", "partially_protected", "not_protected", "unknown", "no_current_instances"]));
  for (const row of coverage.value) {
    const resource = details.resources[row.id];
    let total = 0;
    for (const [id, contribution] of Object.entries(resource.contributions)) {
      const reservation = details.capacityReservations[id];
      const inventory = usage.capacityReservations.find((record) => record.id === id);
      assert.equal(reservation.name, inventory.name);
      assert.equal(reservation.configuredCapacity, inventory.reservedQuantity);
      if (contribution.backedInstanceCount === null) continue;
      if (reservation.assessedCapacity === 0) {
        assert.equal(contribution.backedInstanceCount, 0);
      } else {
        assert.equal(reservation.associatedInstanceIds.state, "complete");
        const own = reservation.associatedInstanceIds.ids.filter((id) => resource.instanceIds.ids.includes(id));
        const others = reservation.associatedInstanceIds.ids.filter((id) => !resource.instanceIds.ids.includes(id));
        assert.equal(contribution.currentInstanceCount, own.length);
        assert.equal(contribution.otherAssociatedInstanceCount, others.length);
        assert.equal(contribution.backedInstanceCount, Math.min(own.length, Math.max(0, reservation.assessedCapacity - others.length)));
      }
      total += contribution.backedInstanceCount;
    }
    if (row.protection.status !== "unknown") assert.equal(row.protection.backedInstanceCount, total);
  }
  const multi = coverage.value.find((row) => details.resources[row.id].modelIds.ids.length === 2);
  const resource = details.resources[multi.id];
  assert.equal(resource.instanceIds.ids.length, 2);
  assert.equal(resource.matchingReservationIds.ids.length, 2);
  assert.equal(new Set(resource.instanceIds.ids.map((id) => details.instances[id].physicalZones[0])).size, 2);
  const shared = details.capacityReservations[resource.matchingReservationIds.ids[1]];
  assert(shared.associatedInstanceIds.ids.some((id) => !Object.hasOwn(details.instances, id)),
    "An outside consumer without optional metadata must still count toward pressure.");
  assert(coverage.value.some((row) => details.resources[row.id].instanceIds.ids.some((id) => {
    const instance = details.instances[id];
    return details.resources[row.id].matchingReservationIds.ids.some((crId) => {
      const cr = details.capacityReservations[crId];
      return instance.subscriptionId !== cr.subscriptionId
        && JSON.stringify(instance.logicalZones) !== JSON.stringify(cr.logicalZones)
        && JSON.stringify(instance.physicalZones) === JSON.stringify(cr.physicalZones);
    });
  })), "Cross-subscription matching uses physical placement, not equal logical labels.");
});

test("failed reservation messaging uses reported capacity rather than configured quantity", () => {
  const { coverage } = generateFixtures();
  const failed = Object.values(coverage.protectionDetails.capacityReservations)
    .filter((reservation) => reservation.provisioningState === "Failed");
  assert(failed.length);
  for (const reservation of failed) {
    const message = reservation.issues.find((issue) => issue.code === "operation_not_succeeded").message;
    assert.match(message, /provisioning state as Failed/);
    assert(message.includes(`using the ${reservation.currentCapacity} reserved units Azure currently reports`));
    assert.match(message, /Check the reservation in Azure for details of the failed operation/);
    assert.doesNotMatch(message, /\bQ\b/);
    const difference = reservation.issues.find((issue) => issue.code === "capacity_difference").message;
    assert(difference.includes(`Configured quantity: ${reservation.configuredCapacity} units`));
    assert(difference.includes(`Azure-reported current capacity: ${reservation.currentCapacity} units`));
    assert.match(difference, /Capacity backing uses the reported current capacity/);
  }
});

test("capacity and membership evidence variants preserve conservative and Unknown boundaries", () => {
  const fixture = () => {
    const { coverage } = generateFixtures();
    const row = coverage.value[0];
    const details = coverage.protectionDetails;
    const id = details.resources[row.id].matchingReservationIds.ids[0];
    return { row, details, reservation: details.capacityReservations[id] };
  };
  for (const state of ["unavailable", "incomplete", "invalid"]) {
    const { row, details, reservation } = fixture();
    reservation.associatedInstanceIds = { state, ids: state === "unavailable" ? [] : [row.id] };
    assert.equal(assessProtection(row, details).status, "unknown");
    reservation.currentCapacity = null;
    reservation.currentCapacityState = "unavailable";
    reservation.assessedCapacity = 0;
    const result = assessProtection(row, details);
    assert.equal(result.status, "not_protected");
    assert.equal(result.backedInstanceCount, 0, "Q=0 does not require membership to prove zero contribution.");
  }
  const { row, details, reservation } = fixture();
  reservation.provisioningState = "Failed";
  reservation.configuredCapacity = 99;
  reservation.allocatedInstanceIds = { state: "unavailable", ids: [] };
  assert.equal(assessProtection(row, details).status, "protected", "Operation/configured quantity and missing allocation do not override valid Q.");
  reservation.allocatedInstanceIds = { state: "complete", ids: [
    "/subscriptions/00000000-0000-4000-8000-000000000001/resourcegroups/rg-demo-outside/providers/microsoft.compute/virtualmachines/conflict",
  ] };
  assert.equal(assessProtection(row, details).status, "unknown");
  reservation.allocatedInstanceIds = { state: "complete", ids: [] };
  reservation.assessedCapacity = null;
  reservation.currentCapacity = null;
  reservation.currentCapacityState = "invalid";
  assert.equal(assessProtection(row, details).status, "unknown");
  const pool = generateFixtures().coverage;
  const aggregate = pool.value.find((row) => pool.protectionDetails.resources[row.id].modelIds.ids.length === 2);
  const resource = pool.protectionDetails.resources[aggregate.id];
  pool.protectionDetails.capacityReservations[resource.matchingReservationIds.ids[0]].assessedCapacity = null;
  assert.equal(assessProtection(aggregate, pool.protectionDetails).status, "unknown");
  assert(Object.values(resource.contributions).some((entry) => entry.backedInstanceCount > 0),
    "Unknown retains known contributions from independent reservations.");
});

test("schema validation rejects contract defects without requiring metadata for outside membership", () => {
  validateCoverage(generateFixtures().coverage);
  for (const change of [
    (coverage) => { delete coverage.protectionDetails; },
    (coverage) => { delete coverage.protectionDetails.resources[coverage.value[0].id]; },
    (coverage) => { coverage.value[0].protection.status = "Fully backed"; },
    (coverage) => { coverage.value[0].protection.backedInstanceCount = true; },
    (coverage) => { coverage.value[0].typeDetails.desiredInstanceCount = 0; },
    (coverage) => { Object.values(coverage.protectionDetails.instances)[0].powerState = "VM running"; },
    (coverage) => { Object.values(coverage.protectionDetails.capacityReservations)[0].associatedInstanceIds.state = "missing"; },
    (coverage) => { delete Object.values(coverage.protectionDetails.instances)[0].modelId; },
    (coverage) => {
      const record = structuredClone(Object.values(coverage.protectionDetails.instances)[0]);
      record.id += "/unsupported-child";
      coverage.protectionDetails.instances[record.id] = record;
    },
    (coverage) => { coverage.metadata.odcrRequirements.definitions.pop(); },
  ]) {
    const coverage = structuredClone(generateFixtures().coverage);
    change(coverage);
    assert.throws(() => validateCoverage(coverage));
  }
});

test("scoped coverage retains all shared evidence and does not reassess hidden pressure", async () => {
  const h = harness();
  const all = (await h.send("/api/odcr/coverage", {})).body;
  const filtered = (await h.send("/api/odcr/coverage", {
    subscriptionIds: [all.value[0].subscriptionId], locations: ["westeurope"],
  })).body;
  assert.equal(filtered.count, 9);
  assert.deepEqual(filtered.protectionDetails, all.protectionDetails);
  for (const row of filtered.value) assert.deepEqual(row.protection, all.value.find((other) => other.id === row.id).protection);
  const empty = (await h.send("/api/odcr/coverage", { subscriptionIds: [] })).body;
  assert.equal(empty.count, 0);
  assert.deepEqual(empty.protectionDetails, all.protectionDetails);
});

test("prerequisite report, issue and status filters and CSV share explicit results", async () => {
  const h = harness();
  for (const script of [
    "js/shared/http.js", "js/shared/resources.js", "js/shared/tables.js",
    "js/shared/business-context.js", "js/shared/report-model.js",
    "js/features/coverage-report-model.js", "js/features/vm-coverage.js",
  ]) h.load(path.join("web", script));
  h.context.coverage = (await h.send("/api/odcr/coverage", {})).body;
  const result = JSON.parse(vm.runInContext(`JSON.stringify((() => {
    const feature = Object.defineProperties(createResourceActionsFeature(), Object.getOwnPropertyDescriptors(createVmCoverageFeature()));
    feature.scheduleCoverageReportCharts = () => {};
    feature.vmMetadata = coverage.metadata;
    feature.protectionDetails = coverage.protectionDetails;
    feature.vms = coverage.value;
    feature.syncVmBusinessContextFilters();
    feature.seedVmFilterOptions(feature.vms);
    feature.rebuildVmView();
    const statuses = ["Supported", "Unsupported", "Unknown"].map((status) => {
      feature.setCoverageFacet("prerequisites", "prerequisiteStatus", status);
      let exported;
      globalThis.downloadCsv = (_name, columns, rows) => exported = rows.map((row) =>
        Object.fromEntries(columns.map(([key, value]) => [key, value(row)])));
      feature.exportVmsCsv();
      const ids = feature.filteredVms.map((row) => row.id);
      const expected = coverage.value.filter((row) => row.odcrSupportabilityStatus === status).map((row) => row.id);
      const csvStatuses = [...new Set(exported.map((row) => row["Prerequisite status"]))];
      feature.clearCoverageReportSelections();
      return { status, ids, expected, csvStatuses };
    });
    const issues = coverage.metadata.odcrRequirements.definitions.map(({ key }) => {
      feature.setCoverageFacet("issues", "prerequisiteIssue", key);
      const ids = feature.filteredVms.map((row) => row.id);
      const expected = coverage.value.filter((row) => row.odcrRequirements.some((result) =>
        result.key === key && ["Failed", "Unknown"].includes(result.status))).map((row) => row.id);
      feature.clearCoverageReportSelections();
      return { key, ids, expected };
    });
    return { statuses, issues };
  })())`, h.context));
  for (const check of result.statuses) {
    assert.deepEqual(check.ids, check.expected, check.status);
    assert.deepEqual(check.csvStatuses, [check.status]);
  }
  for (const check of result.issues) assert.deepEqual(check.ids, check.expected, check.key);
});

test("mixed-resource decisions persist on canonical VM, Uniform VMSS, and pool IDs", async () => {
  const h = harness();
  const rows = (await h.send("/api/odcr/coverage", {})).body.value;
  const types = [...new Set(rows.map((row) => row.resourceType))];
  const ids = types.map((type) => rows.find((row) => row.resourceType === type).id);
  const saved = await h.send("/api/odcr/coverage/decisions", {
    resourceIds: ids.map((id) => id.toUpperCase() + "/"),
    decision: "required", priority: "low", note: "Synthetic mixed-resource review",
  }, "PUT");
  assert.equal(saved.status, 200);
  assert.deepEqual(saved.body.value.map((row) => row.resourceId), ids);
  const reload = harness({ storage: h.localStorage });
  const reloaded = (await reload.send("/api/odcr/coverage", {})).body.value.filter((row) => ids.includes(row.id));
  assert.equal(reloaded.length, 3);
  for (const row of reloaded) {
    assert.equal(row.odcrCoverage.note, "Synthetic mixed-resource review");
    assert.equal(row.odcrCoverage.priority, "low");
    assert.equal(row.odcrCoverage.updatedBy.displayName, "Demo visitor (this browser)");
    assert(!Object.hasOwn(row, "reservationStatus"));
    assert(row.protection.status);
  }
});

test("usage histories illustrate efficient, wasteful, remediated, and emerging reservations", () => {
  const rows = generateFixtures().usage.capacityReservations;
  const total = (values) => values.reduce((sum, value) => sum + value, 0);
  const [efficient, persistent, reduced, deleted, recent, intermittent, growing] = rows;
  assert(efficient.last30DaysUnusedHours <= 5, "An efficient reservation should have negligible waste.");
  assert(persistent.last30DaysUnusedHours >= 500, "Persistent waste should stand out in the monthly total.");
  assert(persistent.last7DaysUnusedHours >= 120);
  assert(total(reduced.unusedHours.slice(0, 7)) >= 120);
  assert(reduced.last7DaysUnusedHours <= 7, "Remediation should leave little recent waste.");
  assert(recent.unusedHours.slice(0, 10).every((hours) => hours === 0));
  assert(recent.last7DaysUnusedHours >= 70, "Recently emerging waste should be visible in the latest week.");
  assert(intermittent.unusedHours.some((hours) => hours >= 10));
  assert(intermittent.unusedHours.filter((hours) => hours <= 1.5).length >= 15);
  assert(growing.last7DaysUnusedHours > total(growing.unusedHours.slice(0, 7)) * 4);
  assert(deleted.unusedHours.slice(-5).every((hours) => hours === 0));
  assert.equal(new Set(rows.map((row) => JSON.stringify(row.unusedHours))).size, rows.length,
    "Reservations must not reuse identical daily histories.");
  const recentStarts = [rows[4], rows[12], rows[20]].map((row) =>
    row.unusedHours.findIndex((hours) => hours > 0)
  );
  assert.equal(new Set(recentStarts).size, 3, "Emerging waste should start on different days.");
  const cleanupDates = [rows[2], rows[10], rows[18]].map((row) =>
    row.unusedHours.findIndex((hours) => hours <= 1)
  );
  assert.equal(new Set(cleanupDates).size, 3, "Cleanup should happen on different days.");
  for (const row of rows) {
    assert(row.unusedHours.every((hours) => Number.isFinite(hours) && hours >= 0 && hours <= 24));
    assert(new Set(row.unusedHours).size >= 2, "Every history should vary over time.");
  }
});

test("global scope intersects subscriptions, locations, and context for both reports", async () => {
  const { send, transport } = harness();
  const catalogue = await (await transport.send("/api/global-filters/catalogue")).json();
  assert.equal(catalogue.subscriptions.length, 3);
  const missing = catalogue.contextFields.find((field) => field.fieldKey === "business_unit").values.find((value) => value.value === null);
  assert.equal(missing.subscriptionCount, 1);
  const scope = {
    subscriptionIds: [catalogue.subscriptions[2].value.toUpperCase()],
    locations: [" WESTEUROPE "],
    contextFilters: [{ fieldKey: "BUSINESS_UNIT", values: [null] }],
  };
  const coverage = await send("/api/odcr/coverage", scope);
  const usage = await send("/api/odcr_usage/list", scope);
  assert.equal(coverage.body.count, 9);
  assert.deepEqual(usage.body.counts, { capacityReservationGroups: 1, capacityReservations: 4 });
  for (const scope of [
    { subscriptionIds: [] }, { locations: [] },
    { contextFilters: [{ fieldKey: "environment", values: ["unknown"] }] },
    { contextFilters: [{ fieldKey: "unavailable", values: [null] }] },
  ]) {
    assert.equal((await send("/api/odcr/coverage", scope)).body.count, 0);
    assert.equal((await send("/api/odcr_usage/list", scope)).body.count, 0);
  }
  assert.equal((await send("/api/odcr/coverage", {
    contextFilters: [{ fieldKey: "environment", values: [] }],
  })).status, 400);
});

test("single and bulk decisions persist, normalize IDs, clear, and reset only demo keys", async () => {
  const h = harness();
  const original = (await h.send("/api/odcr/coverage", {})).body.value;
  const ids = original.slice(0, 2).map((row) => row.id);
  const change = { resourceIds: [ids[0].toUpperCase() + "/", ids[1]], decision: "required", priority: "high", note: " Local review " };
  const saved = await h.send("/api/odcr/coverage/decisions", change, "PUT");
  assert.equal(saved.status, 200);
  assert.equal(saved.body.count, 2);
  assert.equal(saved.body.value[0].odcrCoverage.note, "Local review");
  const reload = harness({ storage: h.localStorage });
  const reloaded = (await reload.send("/api/odcr/coverage", {})).body.value;
  assert.equal(reloaded[0].odcrCoverage.note, "Local review");
  assert.equal(reloaded[1].odcrCoverage.priority, "high");
  assert.deepEqual(reloaded[2], original[2]);
  const cleared = await reload.send("/api/odcr/coverage/decisions", {
    resourceIds: [ids[0]], decision: null, priority: null, note: null,
  }, "PUT");
  assert.equal(cleared.body.value[0].odcrCoverage.decision, null);
  assert(cleared.body.value[0].odcrCoverage.updatedAt);
  h.entries.set("unrelated-project", "keep");
  h.entries.set(h.transport.preferencesKey, "saved preferences");
  h.transport.reset();
  assert.deepEqual([...h.entries], [["unrelated-project", "keep"]]);
  assert.deepEqual((await h.send("/api/odcr/coverage", {})).body.value, original);
});

test("invalid decisions do not partially update local state", async () => {
  const h = harness();
  const id = generateFixtures().coverage.value[0].id;
  for (const change of [
    { resourceIds: [] }, { resourceIds: [id], decision: "required" },
    { resourceIds: [id], decision: "not_required", priority: "high" },
    { resourceIds: [id], decision: null, note: "cannot clear with a note" },
    { resourceIds: [id], decision: "not_required", note: "x".repeat(501) },
  ]) {
    assert.equal((await h.send("/api/odcr/coverage/decisions", change, "PUT")).status, 400);
    assert.equal(h.entries.size, 0);
  }
  assert.equal((await h.send("/api/odcr/coverage/decisions", {
    resourceIds: [id, "/unknown"], decision: "required", priority: "high",
  }, "PUT")).status, 403);
  assert.equal(h.entries.size, 0);
});

test("storage and data-loading failures are explicit and retryable", async () => {
  const storage = {
    getItem: () => null,
    setItem: () => { throw new Error("Storage is full"); },
    removeItem: () => { throw new Error("Storage is blocked"); },
  };
  const h = harness({ storage });
  const response = await h.send("/api/odcr/coverage/decisions", {
    resourceIds: [generateFixtures().coverage.value[0].id], decision: "required", priority: "high",
  }, "PUT");
  assert.equal(response.status, 500);
  assert.match(response.body.message, /Storage is full/);
  assert.equal(h.errors.length, 1);
  assert.throws(() => h.transport.reset(), /Storage is blocked/);
  h.localStorage.getItem = () => "{broken";
  assert.equal((await h.send("/api/odcr/coverage", {})).status, 500);
  let attempts = 0;
  const retry = harness({ loadData: async () => {
    if (++attempts === 1) throw new Error("Missing synthetic data");
    return generateFixtures();
  } });
  assert.equal((await retry.send("/api/odcr/coverage", {})).status, 500);
  assert.equal((await retry.send("/api/odcr/coverage", {})).body.count, 54);
});

test("unknown requests never reach the network or load fixtures", async () => {
  const { transport } = harness({ loadData: async () => { throw new Error("Must not load"); } });
  for (const [url, method] of [
    ["/api/settings", "GET"], ["/api/odcr/coverage", "DELETE"],
    ["https://example.com/api/odcr/coverage", "POST"], ["/.auth/logout", "GET"],
  ]) {
    const response = await transport.send(url, { method });
    assert.equal(response.status, 404);
    assert.match((await response.json()).message, /Unsupported demo request/);
  }
  const identity = await (await transport.send("/api/me")).json();
  assert.equal(identity.authenticated, false);
  assert.equal(identity.local, false);
  assert.equal(identity.capabilities.administer, false);
});

test("aborting one request does not poison another concurrent fixture reader", async () => {
  let resolve;
  const h = harness({ loadData: () => new Promise((done) => { resolve = done; }) });
  const first = new AbortController();
  const pending = h.transport.send("/api/odcr/coverage", { method: "POST", body: "{}", signal: first.signal });
  first.abort();
  await assert.rejects(pending, { name: "AbortError" });
  const other = h.send("/api/odcr_usage/list", {});
  resolve(generateFixtures());
  assert.equal((await other).body.count, 24);
  await assert.rejects(h.transport.send("/api/me", { signal: first.signal }), { name: "AbortError" });
});

test("shared HTTP handling preserves production transport, JSON errors, and cancellation", async () => {
  let call;
  const h = harness({ fetch: async (url, options) => {
    call = { url, options };
    return new Response(JSON.stringify({ value: 1 }), { status: 200 });
  } });
  h.load("web\\js\\shared\\transport.js");
  h.load("web\\js\\shared\\http.js");
  assert.equal((await vm.runInContext('requestJson("/api/real")', h.context)).value, 1);
  assert.equal(call.url, "/api/real");
  h.context.fetch = async () => new Response('{"message":"denied"}', { status: 403 });
  await assert.rejects(vm.runInContext('requestJson("/api/real")', h.context), /denied \(HTTP 403\)/);
});

test("demo bootstrap limits routes and isolates frontend preferences", () => {
  const h = harness();
  h.context.window.location = { hash: "" };
  h.context.window.history = { replaceState: (_, __, hash) => { h.context.window.location.hash = hash; } };
  const index = fs.readFileSync(path.join(ROOT, "web", "index.html"), "utf8");
  for (const [, asset] of index.matchAll(/<script(?: defer)? src="([^"]+)"/g)) {
    if (["alpine.min.js", "echarts.min.js", "js/shared/transport.js"].includes(asset)) continue;
    h.load(path.join("web", asset));
  }
  h.load("demo\\bootstrap.js");
  const app = vm.runInContext("app()", h.context);
  for (const hash of ["", "#/settings", "#/settings/app-scope", "#/allocation-events", "#/unknown"]) {
    h.context.window.location.hash = hash;
    app.applyRoute(false);
    assert.equal(h.context.window.location.hash, "#/odcr/coverage");
    assert.equal(app.page, "vm");
  }
  h.context.window.location.hash = "#/odcr/usage";
  app.applyRoute(false);
  assert.equal(app.odcrTab, "usage");
  app.initializePreferences({});
  assert.match(app._preferenceStorageKey, /^az-capacity\.demo\.v1\./);
  assert.equal(app.odcrUsageMetric, "cost");
  assert.equal(app.odcrUsageIncludeDeleted, false);
  app.setOdcrUsageMetric("hours");
  app.toggleOdcrUsageDeleted();
  const restored = vm.runInContext("app()", h.context);
  restored.initializePreferences({});
  assert.equal(restored.odcrUsageMetric, "hours");
  assert.equal(restored.odcrUsageIncludeDeleted, true);
  assert.equal([...h.entries.keys()].some(key => key.startsWith("az-capacity.frontend-preferences.")), false);
  assert(app.demo.referenceTime);
});

test("Windows demo startup confirms occupied-port shutdown before building", { skip: process.platform !== "win32" }, (t) => {
  fs.mkdirSync(path.join(ROOT, "artifacts"), { recursive: true });
  const directory = fs.mkdtempSync(path.join(ROOT, "artifacts", "demo-start-test-"));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  fs.copyFileSync(path.join(ROOT, "start-demo.ps1"), path.join(directory, "start-demo.ps1"));
  fs.writeFileSync(path.join(directory, "build-demo.ps1"), "Write-Output 'TEST_BUILD'\n");
  for (const scenario of ["free", "decline", "accept", "stop-fails"]) {
    const result = spawnSync("pwsh", ["-NoProfile", "-NonInteractive", "-Command", `
      $ErrorActionPreference = 'Stop'
      $global:occupied = '${scenario}' -ne 'free'
      function Get-NetTCPConnection {
        param($State)
        [pscustomobject]@{ LocalPort = 4199; LocalAddress = '10.0.0.1'; OwningProcess = 998 }
        if ($global:occupied) {
          [pscustomobject]@{ LocalPort = 4199; LocalAddress = '::'; OwningProcess = 999 }
          [pscustomobject]@{ LocalPort = 4199; LocalAddress = '127.0.0.1'; OwningProcess = 999 }
        }
      }
      function Get-Process {
        param($Id)
        if ($Id -ne 999) { throw 'Wrong process selected' }
        [pscustomobject]@{ Id = $Id; ProcessName = 'test-preview' }
      }
      function Read-Host {
        param($Prompt)
        [Console]::WriteLine("TEST_PROMPT: $Prompt")
        if ('${scenario}' -eq 'decline') { return '' }
        return 'yes'
      }
      function Stop-Process {
        param($Id, $Confirm)
        if ($Id -ne 999 -or $Confirm) { throw 'Unsafe shutdown' }
        if ('${scenario}' -eq 'stop-fails') { throw 'TEST_ACCESS_DENIED' }
        [Console]::WriteLine('TEST_STOP')
        $global:occupied = $false
      }
      function Wait-Process { param($InputObject, $Timeout) }
      function node {
        param($Server, $Port)
        if ($Port -ne 4199) { throw 'Wrong preview port' }
        Write-Output 'TEST_SERVE'
        $global:LASTEXITCODE = 0
      }
      & (Join-Path $env:DEMO_START_TEST_DIR 'start-demo.ps1') -Port 4199
    `], { encoding: "utf8", env: { ...process.env, DEMO_START_TEST_DIR: directory }, timeout: 30000 });
    assert.ifError(result.error);
    if (scenario === "stop-fails") {
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /TEST_ACCESS_DENIED/);
    } else {
      assert.equal(result.status, 0, result.stderr);
    }
    if (scenario !== "free") {
      assert.match(result.stdout, /Port 4199 is already used by test-preview \(PID 999\)/);
      assert.equal(result.stdout.match(/TEST_PROMPT/g)?.length, 1);
    }
    if (["free", "accept"].includes(scenario)) {
      assert.match(result.stdout, /TEST_BUILD[\s\S]*TEST_SERVE/);
      if (scenario === "accept") assert.match(result.stdout, /TEST_STOP[\s\S]*TEST_BUILD/);
    } else {
      assert.doesNotMatch(result.stdout, /TEST_STOP|TEST_BUILD|TEST_SERVE/);
      if (scenario === "decline") assert.match(result.stdout, /startup cancelled/);
    }
  }
});

test("packaged demo serves only static project-site files and rejects broken compositions", async (t) => {
  const output = buildDemo();
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(output, "demo", "fixtures.json"), "utf8")),
    generateFixtures(), "The generated sanitized fixtures must match the current schema-5 generator.");
  assert(!fs.existsSync(path.join(output, "function_app.py")));
  assert(!fs.existsSync(path.join(output, "demo", "generate-fixtures.js")));
  const transportPath = path.join(output, "js", "shared", "transport.js");
  const transport = fs.readFileSync(transportPath, "utf8");
  try {
    fs.copyFileSync(path.join(ROOT, "web", "js", "shared", "transport.js"), transportPath);
    assert.throws(() => validatePackage(output), /Demo transport was not selected/);
  } finally {
    fs.writeFileSync(transportPath, transport);
  }
  const server = createPreviewServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const base = `http://127.0.0.1:${server.address().port}`;
  assert.equal((await fetch(base)).url, `${base}/az-capa/`);
  assert.equal((await fetch(`${base}/az-capa/demo/fixtures.json`)).status, 200);
  assert.equal((await fetch(`${base}/az-capa/icons/virtual-machine.svg`)).status, 200);
  for (const url of ["/api/me", "/az-capa/api/me", "/az-capa/local.settings.json", "/az-capa/%2e%2e%2fREADME.md"]) {
    assert.equal((await fetch(base + url)).status, 404);
  }
  assert.equal((await fetch(`${base}/az-capa/`, { method: "POST" })).status, 405);
});
