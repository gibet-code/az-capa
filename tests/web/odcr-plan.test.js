const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { generateFixtures } = require("../../demo/generate-fixtures");

const ROOT = path.resolve(__dirname, "..", "..");
const index = fs.readFileSync(path.join(ROOT, "web", "index.html"), "utf8");
const scripts = [...index.matchAll(/<script src="([^"]+)"/g)]
  .map((match) => match[1]).filter((script) => !script.endsWith(".min.js"));

function harness(requestJson) {
  const context = vm.createContext({
    AbortController, setTimeout, clearTimeout, performance, console, URL,
    window: { location: { hash: "#/odcr/plan" }, innerHeight: 900, innerWidth: 1200 },
  });
  for (const script of scripts) vm.runInContext(fs.readFileSync(path.join(ROOT, "web", script), "utf8"), context);
  const root = vm.runInContext("app()", context);
  const notices = [];
  root.notify = (...args) => notices.push(args);
  root.$nextTick = (callback) => callback();
  root.$refs = {};
  root.identityResolved = true;
  root.user.capabilities.useOdcr = true;
  root.featureSnapshot = { odcr: true };
  if (requestJson) context.requestJson = requestJson;
  return { root, context, notices };
}

function fixture(count = 4) {
  const coverage = generateFixtures().coverage;
  const days = Array.from({ length: 30 }, (_, index) => `2026-11-${String(index + 1).padStart(2, "0")}`);
  const value = Array.from({ length: count }, (_, index) => {
    const source = coverage.value[index % coverage.value.length];
    const row = Object.fromEntries([
      "id", "resourceType", "name", "subscriptionId", "subscriptionName", "resourceGroup",
      "location", "locationDisplayName", "vmSize", "logicalZones", "physicalZones", "typeDetails",
      "businessContext", "odcrSupportabilityStatus", "odcrRequirements",
    ].map((key) => [key, structuredClone(source[key])]));
    row.id += `-plan-${index}`;
    row.name = `plan-resource-${index}`;
    row.period = { hours: { value: 48, state: "complete", reasons: [] }, costs: [
      { currency: "USD", amount: 2.5 }, { currency: "EUR", amount: -0.001 },
    ], coverageState: "complete", observationCount: 1 };
    return row;
  });
  return {
    count, value,
    metadata: {
      ...coverage.metadata, schemaVersion: 1, generation: "synthetic-generation",
      projectionState: "available", publishedAt: "2026-12-01T10:00:00Z",
      window: { start: days[0], end: days.at(-1), days: 30 },
      coverage: {
        state: "complete", days: days.map((date) => ({ date, state: "complete", coveredSourceCount: 1, sourceCount: 1 })),
        completeDates: days, partialDates: [], unavailableDates: [], sourceCount: 1, oldestPublishedAt: "2026-12-01T09:00:00Z",
      },
      exclusions: { avdVms: 3, databricksResources: 5 }, scopeNotice: "Synthetic supported-compute boundary.",
    },
    details: Object.fromEntries(value.map((row) => [row.id, {
      configuration: Object.fromEntries(Object.entries(row).filter(([key]) => !["period", "odcrRequirements", "odcrSupportabilityStatus"].includes(key))),
      caveats: ["Logical continuity is not proven incarnation."],
      daily: days.map((date, index) => ({
        date, hours: { value: index ? 0 : 48, state: "complete", reasons: [] },
        costs: index ? [] : structuredClone(row.period.costs), coverageState: "complete", observationCount: index ? 0 : 1,
        distinctInstances: { value: index ? 0 : 2, state: "complete", reason: null },
      })),
      pricingMix: ["PAYG", "RI 1y", "RI 3y", "SP 1y", "SP 3y", "Spot", "Unknown"].map((bucket, index) => ({
        bucket, hours: { value: index ? 0 : 48, state: "complete", reasons: [] },
        costs: index ? [] : structuredClone(row.period.costs), percentage: index ? 0 : 100,
      })),
      percentageReason: null,
    }])),
  };
}

test("Plan uses the global-scope contract, shared preparation, descriptors and loaded-response drawer", async () => {
  const data = fixture();
  const requests = [];
  const { root } = harness(async (...args) => { requests.push(args); return data; });
  root.globalScope = { subscriptionIds: ["synthetic-sub"], locations: ["westeurope"], contextFilters: [{ fieldKey: "env", values: ["Prod", null] }] };
  await root.loadOdcrPlan();
  assert.equal(requests.length, 1);
  assert.equal(requests[0][0], "/api/odcr/plan");
  assert.equal(requests[0][1].method, "POST");
  assert.deepEqual(JSON.parse(requests[0][1].body), root.globalScope);
  assert.equal(root.odcrPlanLoaded, true);
  assert.equal(root.odcrPlanLoading, false);
  assert.equal(root.odcrPlanRows.length, data.count);
  assert(Object.isFrozen(root.odcrPlanMetadata));
  assert(Object.isFrozen(root.odcrPlanDetails[data.value[0].id].daily));
  assert.equal(typeof Object.getOwnPropertyDescriptor(root, "odcrPlanBusinessContextFields").get, "function");
  assert.equal(root.odcrPlanBusinessContextFields.length, Object.keys(data.metadata.businessContext.fields || data.metadata.businessContext).length);
  const row = root.odcrPlanRows[0];
  root.openOdcrPlanDrawer(row, { isConnected: true, focus() {} });
  assert.equal(root.odcrPlanDrawer.detail, root.odcrPlanDetails[row.id]);
  assert.equal("requirements" in root.odcrPlanDrawer, false);
  assert.equal(requests.length, 1, "drawer opening never downloads history");
  root.closeOdcrPlanDrawer();
  assert.equal(root.odcrPlanDrawer, null);
});

test("load age and duration belong only to the latest successful report, including empty inventory", async () => {
  const pending = [];
  const { root, context } = harness(() => new Promise((resolve, reject) => pending.push({ resolve, reject })));
  let now = 100;
  context.performance = { now: () => now };
  context.Date = class extends Date { static now() { return 1700000000000; } };
  assert.equal(root.odcrPlanLoadedSummaryText(), "");
  const first = root.loadOdcrPlan();
  now = 400;
  const latest = root.loadOdcrPlan();
  assert.equal(root.odcrPlanLoadedAt, null);
  now = 1650;
  pending[1].resolve(fixture(1));
  await latest;
  assert.equal(root.odcrPlanLoadDurationMs, 1250);
  assert.equal(root.odcrPlanLoadedAt, 1700000000000);
  assert.match(root.odcrPlanLoadedSummaryText(), /^1 resources loaded in 1.3 s, less than 1 minute ago$/);
  now = 2200;
  pending[0].resolve(fixture(4));
  await first;
  assert.equal(root.odcrPlanLoadDurationMs, 1250);
  const empty = root.loadOdcrPlan();
  assert.equal(root.odcrPlanLoadedSummaryText(), "");
  now = 2242;
  pending[2].resolve(fixture(0));
  await empty;
  assert.match(root.odcrPlanLoadedSummaryText(), /^0 resources loaded in 42 ms,/);
  const failed = root.loadOdcrPlan();
  pending[3].reject(new Error("Synthetic failure"));
  await failed;
  assert.equal(root.odcrPlanLoadDurationMs, null);
  assert.equal(root.odcrPlanLoadedAt, null);
  assert.equal(root.odcrPlanLoadedSummaryText(), "");
});

test("drawer omits generic continuity copy without mutating evidence or hiding actionable warnings", async () => {
  const data = fixture(1);
  const caveats = [
    "History follows logical ARM identity, not proven resource incarnation. Name/ID reuse and current membership do not prove historical ownership or concurrency.",
    "Some historical ownership evidence is missing, conflicting or ambiguous; unmatched records are omitted.",
    "AKS history requires unique subscription/node-resource-group/historical-pool-name evidence; replaced models can contribute as logical pool continuity.",
  ];
  data.details[data.value[0].id].caveats = caveats;
  const { root } = harness(async () => data);
  await root.loadOdcrPlan();
  root.openOdcrPlanDrawer(root.odcrPlanRows[0]);
  assert.deepEqual(Array.from(root.odcrPlanDrawer.caveats), [caveats[1]]);
  assert.deepEqual(Array.from(root.odcrPlanDrawer.detail.caveats), caveats);
  assert(Object.isFrozen(root.odcrPlanDrawer.detail.caveats));
});

test("daily distinct instances apply only to Uniform VMSS and AKS, not standalone or Flexible VMs", async () => {
  const data = fixture(generateFixtures().coverage.value.length);
  const vms = data.value.filter((row) => row.resourceType === "microsoft.compute/virtualmachines");
  vms[0].typeDetails.isVmssFlexible = false;
  vms[1].typeDetails.isVmssFlexible = true;
  const { root } = harness(async () => data);
  await root.loadOdcrPlan();
  for (const [source, expected] of [
    [vms[0], false], [vms[1], false],
    [data.value.find((row) => row.resourceType === "microsoft.compute/virtualmachinescalesets"), true],
    [data.value.find((row) => row.resourceType === "microsoft.containerservice/managedclusters/agentpools"), true],
  ]) {
    const row = root.odcrPlanRows.find((row) => row.id === source.id);
    root.openOdcrPlanDrawer(row);
    assert.equal(root.odcrPlanDrawer.showDistinctInstances, expected);
    assert.equal(root.odcrPlanDrawer.detail.daily.length, 30);
  }
});

test("local filters OR within a field, AND across fields, search and paginate without changing exclusions", async () => {
  const data = fixture(45);
  data.value.forEach((row, index) => {
    row.subscriptionId = `subscription-${index % 3}`;
    row.vmSize = `size-${index % 2}`;
    row.businessContext = { env: index % 2 ? "Prod" : null };
  });
  data.metadata.businessContext = { env: "Environment" };
  let requests = 0;
  const { root } = harness(async () => { requests++; return data; });
  await root.loadOdcrPlan();
  assert.equal(root.odcrPlanPageCount, 3);
  assert.equal(root.odcrPlanPageRows.length, 20);
  root.setOdcrPlanPage(3);
  assert.equal(root.odcrPlanPageRows.length, 5);
  const filter = (key) => root.odcrPlanFilters.find((item) => item.key === key);
  filter("subscriptionId").selected = ["subscription-0", "subscription-1"];
  filter("vmSize").selected = ["size-1"];
  root.rebuildOdcrPlanView();
  const expected = data.value.filter((row) => ["subscription-0", "subscription-1"].includes(row.subscriptionId) && row.vmSize === "size-1");
  assert.deepEqual(Array.from(root.odcrPlanFilteredRows, (row) => row.id), expected.map((row) => row.id));
  assert.equal(root.odcrPlanPage, 1);
  filter("businessContext:env").selected = ["pROd"];
  root.rebuildOdcrPlanView();
  assert.equal(root.odcrPlanFilteredRows.length, expected.length);
  root.odcrPlanSearch = "plan-resource-1";
  root.rebuildOdcrPlanView();
  assert(root.odcrPlanFilteredRows.every((row) => row.name.includes("plan-resource-1")));
  filter("odcrSupportabilityStatus").selected = ["Unsupported"];
  root.rebuildOdcrPlanView();
  assert(root.odcrPlanFilteredRows.every((row) => row.odcrSupportabilityStatus === "Unsupported"));
  assert.equal(root.odcrPlanMetadata.exclusions.avdVms, 3);
  assert.equal(root.odcrPlanMetadata.exclusions.databricksResources, 5);
  root.resetOdcrPlanFilters();
  assert.equal(root.odcrPlanFilteredRows.length, 45);
  assert.equal(root.odcrPlanFiltersActive, false);
  assert.equal(requests, 1);
  root.setOdcrPlanPageSize("50");
  assert.equal(root.odcrPlanPageRows.length, 45);
});

test("deployment filters preserve multi-zone identity and physical-zone unknowns", async () => {
  const data = fixture(3);
  data.value[0].logicalZones = ["1", "2"];
  data.value[0].physicalZones = ["2", "3"];
  data.value[1].logicalZones = [];
  data.value[1].physicalZones = [];
  data.value[2].logicalZones = ["1"];
  data.value[2].physicalZones = null;
  const { root } = harness(async () => data);
  await root.loadOdcrPlan();
  const filter = root.odcrPlanFilters.find((item) => item.key === "deploymentType");
  filter.selected = ["Zone 2"];
  root.rebuildOdcrPlanView();
  assert.equal(root.odcrPlanFilteredRows.length, 1);
  assert.equal(root.odcrPlanDeployment(root.odcrPlanFilteredRows[0]), "Log Zone 1, 2");
  root.toggleOdcrPlanZones();
  assert.equal(root.odcrPlanDeployment(root.odcrPlanRows[2]), "Unresolved");
  assert.equal(root.odcrPlanDeployment(root.odcrPlanRows[1]), "Regional");
  assert.equal(root.odcrPlanFilteredRows.length, 3);
});

test("presentation preserves exact zero and tiny signed hours/costs, with independent hours quality", async () => {
  const data = fixture(1);
  data.value[0].period.hours = { value: -0.0001, state: "partial", reasons: ["Unsupported unit"] };
  const detail = data.details[data.value[0].id];
  detail.pricingMix[0].hours.value = -0.0001;
  detail.pricingMix.forEach((mix) => { mix.percentage = null; });
  detail.percentageReason = "A pricing bucket has negative net hours.";
  detail.daily[0].distinctInstances = { value: null, state: "unavailable", reason: "Missing reliable identity." };
  const { root, context } = harness(async () => data);
  await root.loadOdcrPlan();
  const cell = context.odcrPlanHoursCell(root.odcrPlanRows[0].period.hours);
  assert.equal(cell.text, "-<0.01");
  assert.match(cell.warning, /Hours Partial: Unsupported unit/);
  assert.equal(root.odcrPlanRows[0].period.coverageState, "complete");
  assert.equal(context.odcrPlanHoursCell({ value: null, state: "unavailable", reasons: ["Missing quantity"] }).text, "—");
  assert.equal(context.odcrPlanHoursCell({ value: 0, state: "complete", reasons: [] }).text,
    (0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
  assert.equal(context.odcrPlanNumber(0.0001), "<0.01");
  assert.equal(root.odcrPlanCost({ amount: -0.001, currency: "EUR" }), "EUR -<0.01");
  assert.match(root.odcrPlanCost({ amount: 2.5, currency: "USD" }), /USD/);
  root.openOdcrPlanDrawer(root.odcrPlanRows[0]);
  assert(root.odcrPlanDrawer.detail.pricingMix.every((mix) => mix.percentage === null), "browser must not fabricate percentages");
  assert.equal(root.odcrPlanDrawer.detail.daily[0].distinctInstances.value, null);
  assert.equal(root.odcrPlanDrawer.detail.daily[0].hours.value, 48, "aggregate instance-hours are never clamped to 24");
  assert.equal(root.odcrPlanRows[0].period.costs.length, 2);
});

test("missing and empty projections retain current inventory without inventing a window or zero", async () => {
  for (const projectionState of ["unavailable", "empty"]) {
    const data = fixture(1);
    data.metadata.projectionState = projectionState;
    data.metadata.window = null;
    data.metadata.generation = projectionState === "unavailable" ? null : "empty-generation";
    data.metadata.coverage = { state: "unavailable", days: [], completeDates: [], partialDates: [], unavailableDates: [], sourceCount: 1, oldestPublishedAt: null };
    data.value[0].period = { hours: { value: null, state: "unavailable", reasons: [] }, costs: [], coverageState: "unavailable", observationCount: 0 };
    const detail = data.details[data.value[0].id];
    detail.daily = [];
    detail.pricingMix.forEach((mix) => { mix.hours = { value: null, state: "unavailable", reasons: [] }; mix.costs = []; mix.percentage = null; });
    const { root } = harness(async () => data);
    await root.loadOdcrPlan();
    assert.equal(root.odcrPlanLoaded, true);
    assert.equal(root.odcrPlanRows.length, 1);
    assert.match(root.odcrPlanObservationNotice, /No observation window/);
    assert.match(root.odcrPlanObservationNotice, projectionState === "empty" ? /no committed snapshots/ : /Projection unavailable/);
  }
});

test("refresh cancellation rejects late success and late errors, clearing old rows and drawers", async () => {
  const pending = [];
  const { root, notices } = harness((url, options) => new Promise((resolve, reject) => pending.push({ resolve, reject, options })));
  const first = root.loadOdcrPlan();
  const second = root.loadOdcrPlan();
  assert.equal(pending[0].options.signal.aborted, true);
  pending[1].resolve(fixture(1));
  await second;
  root.openOdcrPlanDrawer(root.odcrPlanRows[0]);
  pending[0].resolve(fixture(4));
  await first;
  assert.equal(root.odcrPlanRows.length, 1);
  assert(root.odcrPlanDrawer);
  const third = root.loadOdcrPlan();
  assert.equal(root.odcrPlanRows.length, 0);
  assert.equal(root.odcrPlanDrawer, null);
  assert.equal(root.odcrPlanMetadata, null);
  assert.equal(root.odcrPlanLoaded, false);
  const fourth = root.loadOdcrPlan();
  pending[2].reject(new Error("Late stale error"));
  await third;
  assert.equal(root.odcrPlanLoading, true);
  assert.equal(notices.length, 0);
  pending[3].reject(new Error("Report retrieval failed"));
  await fourth;
  assert.equal(root.odcrPlanLoading, false);
  assert.equal(root.odcrPlanLoaded, false);
  assert.match(root.odcrPlanError, /Report retrieval failed/);
});

test("global-scope changes invalidate inactive Plan requests and reload the active Plan with committed scope", async () => {
  const pending = [];
  const { root } = harness((url, options) => new Promise((resolve) => pending.push({ resolve, options })));
  const old = root.loadOdcrPlan();
  root.page = "vm";
  root.odcrTab = "usage";
  root.loadOdcrUsage = async () => {};
  await root.commitGlobalScope({ subscriptionIds: ["new-sub"], locations: null, contextFilters: [] });
  assert.equal(pending[0].options.signal.aborted, true);
  pending[0].resolve(fixture(4));
  await old;
  assert.equal(root.odcrPlanRows.length, 0);
  assert.equal(root.odcrPlanMetadata, null);
  assert.equal(root.odcrPlanLoaded, false);
  root.odcrTab = "plan";
  const committed = root.commitGlobalScope({ subscriptionIds: ["third-sub"], locations: null, contextFilters: [] });
  assert.deepEqual(JSON.parse(pending[1].options.body), { subscriptionIds: ["third-sub"] });
  pending[1].resolve(fixture(1));
  await committed;
  assert.equal(root.odcrPlanRows.length, 1);
});

test("switching global scope on Plan cannot publish inactive Coverage or Usage responses from the previous scope", async () => {
  const pending = new Map();
  const { root } = harness((url, options) => new Promise((resolve) => pending.set(url, { resolve, options })));
  const coverage = root.loadVms();
  const usage = root.loadOdcrUsage();
  root.page = "vm";
  root.odcrTab = "plan";
  const plan = root.commitGlobalScope({ subscriptionIds: ["new-sub"], locations: null, contextFilters: [] });
  assert.equal(pending.get("/api/odcr/coverage").options.signal.aborted, true);
  assert.equal(pending.get("/api/odcr_usage/list").options.signal.aborted, true);
  const old = generateFixtures();
  pending.get("/api/odcr/coverage").resolve(old.coverage);
  pending.get("/api/odcr_usage/list").resolve(old.usage);
  pending.get("/api/odcr/plan").resolve(fixture(1));
  await Promise.all([coverage, usage, plan]);
  assert.equal(root.vmsLoaded, false);
  assert.equal(root.odcrUsageLoaded, false);
  assert.equal(root.vmsLoading, false);
  assert.equal(root.odcrUsageLoading, false);
  assert.equal(root.vms.length, 0);
  assert.equal(root.odcrUsageRows.length, 0);
  assert.equal(root.odcrPlanLoaded, true);
});

test("Plan route loads once, honors feature guards and cancels pending requests when leaving", async () => {
  let resolve;
  let requests = 0;
  let signal;
  const { root, context } = harness((url, options) => {
    requests++;
    signal = options.signal;
    return new Promise((complete) => { resolve = complete; });
  });
  root.applyRoute();
  root.applyRoute();
  assert.equal(root.odcrTab, "plan");
  assert.equal(requests, 1);
  context.window.location.hash = "#/settings";
  root.user.capabilities.administer = true;
  root.applyRoute();
  assert.equal(signal.aborted, true);
  resolve(fixture());
  await new Promise((complete) => setImmediate(complete));
  assert.equal(root.odcrPlanLoaded, false);
  assert.equal(root.odcrPlanRows.length, 0);
  context.window.location.hash = "#/odcr/plan";
  root.featureSnapshot = { odcr: false, allocation_events: true };
  root.applyRoute();
  assert.equal(context.window.location.hash, "#/allocation-events");
  assert.equal(requests, 1);
});

test("the first Plan request waits for identity preferences and context reconciliation", async () => {
  const requests = [];
  const stored = JSON.stringify({
    schemaVersion: 1,
    globalScope: {
      subscriptionIds: ["restored-sub"], locations: ["westeurope"],
      contextFilters: [{ fieldKey: "env", values: ["Prod"] }, { fieldKey: "removed", values: ["Old"] }],
    },
  });
  let written;
  const { root, context } = harness(async (url, options) => {
    requests.push({ url, options });
    if (url === "/api/features") return { features: [{ id: "odcr", enabled: true }] };
    if (url === "/api/global-filters/catalogue") return { contextFields: [{ fieldKey: "env", values: [] }] };
    assert.equal(url, "/api/odcr/plan");
    return fixture(1);
  });
  context.window.localStorage = {
    getItem: () => stored, setItem: (key, value) => { written = JSON.parse(value); }, removeItem() {},
  };
  root.identityResolved = false;
  root.fetchUser = async function () {
    assert.equal(requests.length, 0);
    this.user = { local: true, capabilities: { useOdcr: true, administer: false } };
  };
  root.applyRoute(false);
  assert.equal(requests.length, 0);
  await root.initializeIdentityPreferencesAndRoute();
  await new Promise((complete) => setImmediate(complete));
  assert.deepEqual(requests.map((request) => request.url), ["/api/features", "/api/global-filters/catalogue", "/api/odcr/plan"]);
  assert.deepEqual(JSON.parse(requests[2].options.body), {
    subscriptionIds: ["restored-sub"], locations: ["westeurope"], contextFilters: [{ fieldKey: "env", values: ["Prod"] }],
  });
  assert.equal(root.odcrPlanLoaded, true);
  assert.equal(written.globalScope.contextFilters.length, 1);
});

test("complete zero-match history and an empty inventory remain distinct from errors", async () => {
  const data = fixture(1);
  const row = data.value[0];
  row.period = { hours: { value: 0, state: "complete", reasons: [] }, costs: [], coverageState: "complete", observationCount: 0 };
  data.details[row.id].daily.forEach((day) => {
    day.hours.value = 0;
    day.costs = [];
    day.distinctInstances.value = 0;
    day.observationCount = 0;
  });
  data.details[row.id].pricingMix.forEach((mix) => {
    mix.hours.value = 0;
    mix.costs = [];
    mix.percentage = null;
  });
  const { root } = harness(async () => data);
  await root.loadOdcrPlan();
  assert.equal(root.odcrPlanLoaded, true);
  assert.equal(root.odcrPlanRows[0].period.hours.value, 0);
  assert.equal(root.odcrPlanRows[0].period.costs.length, 0);
  assert.equal(root.odcrPlanError, "");
  const empty = harness(async () => fixture(0)).root;
  await empty.loadOdcrPlan();
  assert.equal(empty.odcrPlanLoaded, true);
  assert.equal(empty.odcrPlanPageCount, 1);
  assert.equal(empty.odcrPlanRows.length, 0);
  assert.equal(empty.odcrPlanError, "");
  assert(empty.odcrPlanMetadata);
});

test("drawer keyboard lifecycle traps focus, respects action menus, restores connected trigger and invalidates safely", async () => {
  const { root } = harness(async () => fixture(1));
  await root.loadOdcrPlan();
  const focused = [];
  const first = { isConnected: true, focus() { focused.push("close"); }, getClientRects() { return [{}]; } };
  const last = { focus() { focused.push("last"); }, getClientRects() { return [{}]; } };
  const trigger = { isConnected: true, focus() { focused.push("trigger"); } };
  root.openOdcrPlanDrawer(root.odcrPlanRows[0], trigger);
  assert.deepEqual(focused, [], "opening must not resolve the nested drawer ref through root $refs");
  root.focusOdcrPlanDrawer(first, root.odcrPlanRows[0].id);
  assert.deepEqual(focused, ["close"]);
  const key = (key, target, shiftKey = false) => {
    const event = { key, target, shiftKey, currentTarget: { querySelectorAll: () => [first, last] }, preventDefault() { this.prevented = true; }, stopPropagation() {} };
    root.odcrPlanDrawerKeydown(event);
    return event;
  };
  assert.equal(key("Tab", last).prevented, true);
  assert.equal(focused.at(-1), "close");
  assert.equal(key("Tab", first, true).prevented, true);
  assert.equal(focused.at(-1), "last");
  root.copyMenu = { trigger, items: [] };
  key("Escape", last);
  assert(root.odcrPlanDrawer, "Escape closes a resource action menu before the drawer");
  assert.equal(root.copyMenu, null);
  last.focus();
  const queued = [];
  root.$nextTick = (callback) => queued.push(callback);
  key("Escape", last);
  assert.equal(root.odcrPlanDrawer, null);
  assert.equal(focused.at(-1), "last", "focus restoration waits for inert to clear");
  queued.shift()();
  assert.equal(focused.at(-1), "trigger");
  root.openOdcrPlanDrawer(root.odcrPlanRows[0], trigger);
  root.invalidateOdcrPlan();
  queued.splice(0).forEach((callback) => callback());
  assert.equal(focused.at(-1), "trigger");
  assert.equal(root.odcrPlanDrawer, null);
});

test("mounted drawer focus uses its own scope and ignores stale or detached controls", async () => {
  const { root } = harness(async () => fixture(1));
  await root.loadOdcrPlan();
  const focused = [];
  const control = { isConnected: true, focus: () => focused.push("close") };
  const row = root.odcrPlanRows[0];
  root.openOdcrPlanDrawer(row);
  assert.equal(root.$refs.odcrPlanClose, undefined);
  root.focusOdcrPlanDrawer(control, "stale-resource");
  assert.equal(focused.length, 0);
  root.focusOdcrPlanDrawer(control, row.id);
  assert.deepEqual(focused, ["close"]);
  control.isConnected = false;
  root.focusOdcrPlanDrawer(control, row.id);
  root.closeOdcrPlanDrawer(false);
  control.isConnected = true;
  root.focusOdcrPlanDrawer(control, row.id);
  assert.deepEqual(focused, ["close"]);
  assert.match(index, /x-init="\$nextTick\(\(\) => focusOdcrPlanDrawer\(\$refs\.odcrPlanClose, plan\.row\.id\)\)"/);
});

test("warning Escape bindings hide explanations and bubble to close the owning drawer", async () => {
  const { root } = harness(async () => fixture(1));
  await root.loadOdcrPlan();
  const bindings = [...index.matchAll(/@keydown\.escape([.\w-]*)="(hintOpen = false)"/g)];
  assert(bindings.length >= 4);
  for (const [, modifiers, expression] of bindings) {
    root.openOdcrPlanDrawer(root.odcrPlanRows[0]);
    const state = { hintOpen: true };
    const event = { key: "Escape", stopped: false, stopPropagation() { this.stopped = true; }, preventDefault() {} };
    if (modifiers.split(".").includes("stop")) event.stopPropagation();
    new Function("state", "$event", `with (state) { ${expression}; }`)(state, event);
    if (!event.stopped) root.odcrPlanDrawerKeydown(event);
    assert.equal(state.hintOpen, false);
    assert.equal(root.odcrPlanDrawer, null, "focused warning must not swallow dialog Escape");
  }
});

test("malformed history contracts are errors, never successful empty reports", async () => {
  for (const mutate of [
    (data) => { data.metadata.schemaVersion = 2; },
    (data) => { data.value[0].period.hours.value = NaN; },
    (data) => { data.value[0].period.hours.state = "guessed"; },
    (data) => { data.value[0].odcrRequirements = []; },
    (data) => { delete data.details[data.value[0].id]; },
    (data) => { data.details["unrelated-resource"] = {}; },
  ]) {
    const data = fixture(1);
    mutate(data);
    const { root } = harness(async () => data);
    await root.loadOdcrPlan();
    assert.equal(root.odcrPlanLoaded, false);
    assert.equal(root.odcrPlanRows.length, 0);
    assert(root.odcrPlanError);
  }
});
