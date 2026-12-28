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
  const value = Array.from({ length: count }, (_, index) => {
    const source = coverage.value[index % coverage.value.length];
    const row = Object.fromEntries([
      "id", "resourceType", "name", "subscriptionId", "subscriptionName", "resourceGroup",
      "location", "locationDisplayName", "vmSize", "logicalZones", "physicalZones", "typeDetails",
      "businessContext", "odcrSupportabilityStatus", "odcrRequirements",
    ].map((key) => [key, structuredClone(source[key])]));
    row.id += `-plan-${index}`;
    row.name = `plan-resource-${index}`;
    return row;
  });
  return {
    count, value,
    metadata: {
      ...coverage.metadata, schemaVersion: 2,
      exclusions: { avdVms: 3, databricksResources: 5 }, scopeNotice: "Synthetic supported-compute boundary.",
    },
  };
}

test("Plan loads inventory once with the global-scope contract", async () => {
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
  assert.equal(root.odcrPlanRows.length, data.count);
  assert.equal(typeof Object.getOwnPropertyDescriptor(root, "odcrPlanBusinessContextFields").get, "function");
  const empty = harness(async () => fixture(0)).root;
  await empty.loadOdcrPlan();
  assert.equal(empty.odcrPlanLoaded, true);
  assert.equal(empty.odcrPlanError, "");
});

test("malformed inventory is an error, never an empty table", async () => {
  for (const damage of [
    (data) => { data.metadata.schemaVersion = 1; }, (data) => { data.count = 1; }, (data) => { delete data.value; },
    (data) => { data.value[1].id = data.value[0].id; }, (data) => { data.metadata.exclusions.avdVms = null; },
  ]) {
    const data = fixture(2);
    damage(data);
    const { root } = harness(async () => data);
    await root.loadOdcrPlan();
    assert.equal(root.odcrPlanLoaded, false);
    assert.match(root.odcrPlanError, /contract is invalid/);
  }
});

test("selection covers a page or every filtered resource and follows the filters", async () => {
  const { root } = harness(async () => fixture(45));
  await root.loadOdcrPlan();
  const opened = [];
  root.openOdcrSimulation = (rows, trigger, definitions) => opened.push({ ids: rows.map((row) => row.id), definitions });
  root.setOdcrPlanSelected([root.odcrPlanPageRows[0]], true);
  assert.equal(root.odcrPlanPagePartlySelected, true);
  root.setOdcrPlanSelected(root.odcrPlanPageRows, true);
  assert.equal(root.odcrPlanPageSelected, true);
  assert.equal(root.odcrPlanSelectedCount, 20);
  root.setOdcrPlanPage(2);
  assert.equal(root.odcrPlanSelectedCount, 20, "changing page keeps the selection");
  assert.equal(root.odcrPlanPageSelected, false);
  root.setOdcrPlanSelected(root.odcrPlanFilteredRows, true);
  assert.equal(root.odcrPlanSelectedCount, 45);
  const menu = () => {
    root.openOdcrPlanSimulateMenu({ getBoundingClientRect: () => ({ left: 100, right: 180, top: 10, bottom: 40 }) });
    const { items, left } = root.copyMenu;
    root.closeCopyMenu(false);
    return { items, left, state: Array.from(items, (item) => [item.label, item.disabled]) };
  };
  root.$refs.copyMenu = { querySelector: () => null, focus() {} };
  let opening = menu();
  assert.equal(opening.left, 100, "the menu starts under its button");
  assert.deepEqual(opening.state, [["All filtered resources (45)", false], ["Selected resources (45)", false]]);
  opening.items[1].action();
  assert.deepEqual([...opened[0].ids], Array.from(root.odcrPlanRows, (row) => row.id));
  assert(opened[0].definitions.length > 0);
  root.odcrPlanSearch = "plan-resource-1";
  root.rebuildOdcrPlanView();
  assert.equal(root.odcrPlanSelectedCount, 0, "filtering clears the selection, as in Coverage");
  opening = menu();
  assert.deepEqual(opening.state, [["All filtered resources (11)", false], ["Selected resources (0)", true]]);
  opening.items[0].action();
  assert.equal(opened[1].ids.length, 11);
  root.odcrPlanFilteredRows = Array.from({ length: 501 }, (_, index) => ({ id: `id-${index}` }));
  assert.deepEqual(menu().state[0], ["All filtered resources (501, maximum 500)", true]);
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

test("refresh cancellation rejects late success and late errors, clearing old rows and drawers", async () => {
  const pending = [];
  const { root, notices } = harness((url, options) => new Promise((resolve, reject) => pending.push({ resolve, reject, options })));
  const first = root.loadOdcrPlan();
  const second = root.loadOdcrPlan();
  assert.equal(pending[0].options.signal.aborted, true);
  pending[1].resolve(fixture(1));
  await second;
  root.odcrSimulation = { id: null, rows: [root.odcrPlanRows[0]] };
  pending[0].resolve(fixture(4));
  await first;
  assert.equal(root.odcrPlanRows.length, 1);
  assert(root.odcrSimulation);
  const third = root.loadOdcrPlan();
  assert.equal(root.odcrPlanRows.length, 0);
  assert.equal(root.odcrSimulation, null);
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
