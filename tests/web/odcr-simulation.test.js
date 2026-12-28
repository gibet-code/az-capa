const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "..", "..");
const index = fs.readFileSync(path.join(ROOT, "web", "index.html"), "utf8");
const scripts = [...index.matchAll(/<script src="([^"]+)"/g)]
  .map((match) => match[1]).filter((script) => !script.endsWith(".min.js"));
const ROW = { id: "/subscriptions/s/resourcegroups/rg/providers/microsoft.compute/virtualmachines/a", name: "a", resourceType: "microsoft.compute/virtualmachines" };
const plain = (value) => JSON.parse(JSON.stringify(value));

function line(overrides = {}) {
  return {
    lineId: "one", location: "westeurope", size: "Standard_D4s_v5", physicalZone: "westeurope-az1",
    recommended: { quantity: 2, low: 2, high: 2, source: "metrics" }, slotUsage: [1, 0.95, 0.5], usageEstimated: false,
    zoneSplitEstimated: false, rates: [{ basis: "historical", currency: "EUR", hourly: 0.1 }], pricingMix: [],
    contributions: [], tooLittleHistory: [], metricsIssues: [], warnings: [], ...overrides,
  };
}

function result(...lines) {
  return {
    window: { start: "2026-11-16", end: "2026-12-15", days: 30 }, existingReservationsDeducted: false,
    lines, excluded: [], tooLittleHistory: [], zoneMappings: [],
  };
}

const GRAPH = { lineId: "one", start: "2026-11-16", intervalMinutes: 60, source: "metrics", average: [1, 3, null, 2], peak: [1, 4, null, 2] };

// Answers the simulation routes; `script` lists the statuses returned by successive polls.
function harness({ script = [{ status: "ready" }], list = result(line()), graph = GRAPH, start } = {}) {
  const calls = [];
  const context = vm.createContext({
    AbortController, clearTimeout, performance, console, URL, setTimeout: (callback) => setImmediate(callback),
    window: { location: { hash: "#/odcr/plan" }, innerHeight: 900, innerWidth: 1200 },
  });
  for (const script of scripts) vm.runInContext(fs.readFileSync(path.join(ROOT, "web", script), "utf8"), context);
  const root = vm.runInContext("app()", context);
  root.$nextTick = (callback) => callback();
  let poll = 0;
  context.requestJson = async (url, options = {}) => {
    calls.push([options.method || "GET", url]);
    if (options.method === "POST") return start ? start(JSON.parse(options.body)) : { simulationId: "sim", status: "running" };
    if (url.includes("/shopping-list")) return structuredClone(list);
    if (url.includes("/running-count")) { if (graph instanceof Error) throw graph; return structuredClone(graph); }
    return script[Math.min(poll++, script.length - 1)];
  };
  context.requestResponse = async (url, options) => { calls.push([options.method, url]); };
  const charts = [];
  context.createEchartsAdapter = () => ({ render: (element, option) => charts.push(option), dispose: () => charts.push("disposed") });
  return { root, context, calls, charts };
}

test("quantity, usage, unused hours and cost follow the ranked reservations", () => {
  const { context } = harness();
  const near = (actual, expected) => assert(Math.abs(actual - expected) < 1e-9, `${actual} is not ${expected}`);
  const at = (quantity, value = line()) => context.odcrSimulationQuantity(value, quantity);
  near(at(2).usage, 0.975);
  near(at(2).unusedHours, 36);
  near(at(2).costs[0].amount, 3.6);
  near(at(2).uncoveredHours, 360);
  near(at(2).covered, 1.95 / 2.45);
  near(at(3).covered, 1);
  assert.equal(at(0).covered, 0);
  assert.equal(at(1, line({ slotUsage: [] })).covered, null, "no usage never looks covered");
  // Above the past peak, an extra reservation is entirely unused.
  near(at(4).unusedHours, 36 + 360 + 720);
  assert.equal(at(0).usage, null);
  assert.deepEqual(plain(at(0).costs), [{ currency: "EUR", amount: 0 }]);
  assert.equal(at(2, line({ rates: [] })).costs, null);
  assert.deepEqual(plain(at(0, line({ rates: [] })).costs), []);
});

test("step hints describe the next and the removed reservation, not the line average", () => {
  const { context } = harness();
  assert.match(context.odcrSimulationStepText(line(), 2, 1), /^Reservation 3: used 50% of the time, 360 unused hours, \+.*36[.,]00.* a month\. Covered goes from 79[.,]6% to 100%\.$/);
  assert.match(context.odcrSimulationStepText(line(), 2, -1), /^Without reservation 2: saves .*3[.,]60.* a month, leaves 684 used hours a month uncovered\. Covered goes from 79[.,]6% to 40[.,]8%\.$/);
  assert.match(context.odcrSimulationStepText(line(), 3, 1), /used 0% of the time, 720 unused hours.*Covered stays at 100%\.$/);
  assert.match(context.odcrSimulationStepText(line({ rates: [] }), 2, 1), /cost not available\. Covered goes/);
  assert.equal(context.odcrSimulationStepText(line(), 0, -1), "No reservation to remove.");
});

test("totals keep currencies apart and say when a price is missing", () => {
  const { context } = harness();
  const lines = [line(), line({ lineId: "two", rates: [{ currency: "USD", hourly: 1 }] }), line({ lineId: "three", rates: [] })];
  const totals = (quantities) => plain(context.odcrSimulationTotals(lines, quantities));
  const all = totals({ one: 2, two: 2, three: 2 });
  assert.equal(all.quantity, 6);
  assert.equal(Math.round(all.uncoveredHours), 1080);
  assert.deepEqual(all.costs.map((cost) => [cost.currency, Math.round(cost.amount * 100) / 100]), [["EUR", 3.6], ["USD", 36]]);
  assert.equal(all.incomplete, true);
  assert.equal(Math.round(all.covered * 1000), 796);
  assert.equal(all.lowLines, 3);
  assert.equal(totals({ one: 3, two: 3, three: 2 }).lowLines, 1, "a good average still reports the weak line");
  assert.equal(totals({ one: 2, two: 2, three: 0 }).incomplete, false);
});

test("covered colors follow the displayed value", () => {
  const { context } = harness();
  const levels = [1, 0.95, 0.9496, 0.9494, 0.8, 0.7994, 0, null].map((covered) => context.odcrSimulationCoveredLevel({ covered, uncoveredHours: 50 }));
  assert.deepEqual(levels, ["good", "good", "good", "warn", "warn", "low", "low", ""]);
  assert.equal(context.odcrSimulationCoveredLevel({ covered: 0, uncoveredHours: 0.4 }), "", "no visible uncovered hour, no alarm");
});

test("regions are ordered by running hours in the list and the header", async () => {
  const names = { a: "Alpha", b: "Beta", c: "Gamma", d: "Delta" };
  const rows = Object.entries(names).map(([location, locationDisplayName]) => ({ ...ROW, id: ROW.id + location, location: location.toUpperCase(), locationDisplayName, resourceGroup: "rg", vmSize: "size", subscriptionId: location === "a" ? "s1" : "s2", subscriptionName: location === "a" ? "One" : "Two" }));
  const at = (location, lineId, slotUsage) => line({ lineId, location, slotUsage, recommended: { quantity: 0, low: 0, high: 0, source: "billing" } });
  const { root } = harness({ list: result(at("a", "1", []), at("b", "2", [0.5]), at("c", "3", [0.4]), at("c", "4", [0.4]), at("d", "5", [0.3])) });
  const header = () => plain(root.odcrSimulationHeader).map((item) => [item.label, item.text, item.title]);
  const opening = root.openOdcrSimulation(rows);
  assert.deepEqual(header(), [["Subscription", "Two, One", "Two, One"], ["Region", "4 regions", "Alpha, Beta, Gamma, Delta"]], "no order is claimed before it is known");
  await opening;
  assert.deepEqual(plain(root.odcrSimulation.regions).map((region) => [region.name, region.lines.map((item) => item.lineId)]),
    [["Gamma", ["3", "4"]], ["Beta", ["2"]], ["Delta", ["5"]], ["Alpha", ["1"]]]);
  assert.deepEqual(header()[1], ["Region", "Gamma, Beta, Delta and 1 other", "Gamma, Beta, Delta, Alpha"]);
  root.openOdcrSimulation([rows[0]]);
  assert.deepEqual(header().map((item) => item.slice(0, 2)), [["Resource group", "rg"], ["Subscription", "One"], ["Region", "Alpha"], ["Size", "size"]]);
});

test("a simulation runs start, status and list in order, loads a graph on demand, then is discarded on close", async () => {
  const { root, calls, charts } = harness({ script: [
    { status: "running", progress: { label: "Reading billing data", complete: 0.1 } }, { status: "ready" },
  ] });
  const focused = [];
  const opening = root.openOdcrSimulation([ROW], { isConnected: true, focus: () => focused.push("trigger") });
  assert.equal(root.odcrSimulation.status, "running");
  await opening;
  assert.equal(root.odcrSimulation.status, "ready");
  assert.deepEqual(plain(root.odcrSimulation.quantities), { one: 2 });
  assert.equal(root.odcrSimulation.expanded, null, "every line starts collapsed");
  await root.toggleOdcrSimulationLine(root.odcrSimulation.result.lines[0]);
  assert.deepEqual(calls, [
    ["POST", "/api/odcr/simulations"], ["GET", "/api/odcr/simulations/sim"], ["GET", "/api/odcr/simulations/sim"],
    ["GET", "/api/odcr/simulations/sim/shopping-list?sharing=all"],
    ["GET", "/api/odcr/simulations/sim/running-count?sharing=all&lineId=one"],
  ]);
  assert.match(plain(root.odcrSimulation.graphs).one.source, /metrics/);
  root.mountOdcrSimulationChart({ isConnected: true });
  root.changeOdcrSimulationQuantity(root.odcrSimulation.result.lines[0], 1);
  assert.equal(calls.length, 5, "changing a quantity needs no request");
  assert.equal(charts.at(-1).series[0].markLine.data[0].yAxis, 3);
  root.closeOdcrSimulation();
  assert.deepEqual(calls.at(-1), ["DELETE", "/api/odcr/simulations/sim"]);
  assert.equal(charts.at(-1), "disposed");
  assert.deepEqual(focused, ["trigger"]);
});

test("closing before the start answer still discards the simulation", async () => {
  let answer;
  const { root, calls } = harness({ start: () => new Promise((resolve) => { answer = resolve; }) });
  const opening = root.openOdcrSimulation([ROW]);
  root.closeOdcrSimulation();
  answer({ simulationId: "late" });
  await opening;
  assert.equal(root.odcrSimulation, null);
  assert.deepEqual(calls, [["POST", "/api/odcr/simulations"], ["DELETE", "/api/odcr/simulations/late"]]);
});

test("failures are shown with their reason and never as an empty result", async () => {
  let { root } = harness({ script: [{ status: "failed", error: { code: "incomplete_billing_data", message: "Only 3 days." } }] });
  await root.openOdcrSimulation([ROW]);
  assert.equal(root.odcrSimulation.status, "failed");
  assert.equal(root.odcrSimulation.error, "Only 3 days.");
  for (const damage of [
    (data) => { data.lines[0].slotUsage = [2]; }, (data) => { delete data.lines[0].recommended; },
    (data) => { data.existingReservationsDeducted = true; }, (data) => { data.lines.push(data.lines[0]); },
  ]) {
    const list = result(line());
    damage(list);
    ({ root } = harness({ list }));
    await root.openOdcrSimulation([ROW]);
    assert.match(root.odcrSimulation.error, /contract is invalid/);
  }
  ({ root } = harness({ graph: new Error("Down") }));
  await root.openOdcrSimulation([ROW]);
  await root.toggleOdcrSimulationLine(root.odcrSimulation.result.lines[0]);
  assert.equal(root.odcrSimulation.status, "ready", "a missing graph keeps the result usable");
  assert.match(root.odcrSimulation.graphError, /Down/);
});

test("closing asks first only when a quantity was changed", async () => {
  const { root, context } = harness();
  const asked = [];
  context.confirm = (text) => { asked.push(text); return false; };
  await root.openOdcrSimulation([ROW]);
  const [first] = root.odcrSimulation.result.lines;
  root.changeOdcrSimulationQuantity(first, 1);
  root.requestCloseOdcrSimulation();
  assert(root.odcrSimulation);
  assert.equal(asked.length, 1);
  root.changeOdcrSimulationQuantity(first, -1);
  for (let index = 0; index < 5; index++) root.changeOdcrSimulationQuantity(first, -1);
  assert.equal(root.odcrSimulation.quantities.one, 0, "quantities never go below zero");
  assert.equal(root.odcrSimulationEdited, true);
  root.setOdcrSimulationQuantity(first, first.recommended.quantity);
  assert.equal(root.odcrSimulationEdited, false, "back to the recommendation");
  root.setOdcrSimulationQuantity(first, 0);
  root.changeOdcrSimulationQuantity(first, 1);
  root.changeOdcrSimulationQuantity(first, 1);
  root.odcrSimulationKeydown({ key: "Escape", preventDefault() {}, stopPropagation() {} });
  assert.equal(root.odcrSimulation, null);
  assert.equal(asked.length, 1);
});

test("focus stays inside the drawer", async () => {
  const { root } = harness();
  await root.openOdcrSimulation([ROW]);
  const focused = [];
  const control = (name) => ({ focus: () => focused.push(name), getClientRects: () => [{}] });
  const controls = [control("first"), control("last")];
  const tab = (target, shiftKey) => root.odcrSimulationKeydown({
    key: "Tab", target, shiftKey, currentTarget: { querySelectorAll: () => controls }, preventDefault() {},
  });
  tab(controls[1], false);
  tab(controls[0], true);
  assert.deepEqual(focused, ["first", "last"]);
});

test("notes explain estimates, zones, short history and warnings in plain words", () => {
  const { context } = harness();
  const notes = context.odcrSimulationLineNotes(line({
    recommended: { quantity: 8, low: 7, high: 8, source: "estimate" }, usageEstimated: true, zoneSplitEstimated: true,
    metricsIssues: [{ resourceId: "a", reason: "accessDenied" }], tooLittleHistory: ["b"],
  }));
  assert.match(notes[0], /between 7 and 8.*isn't allowed to read/);
  assert.match(notes[1], /split between zones is an estimate/);
  assert.match(notes[2], /^1 resource has less than 14 days/);
  assert.equal(context.odcrSimulationLineNotes(line()).length, 0);
  const definitions = [{ key: "availabilitySet", label: "No availability set" }];
  assert.equal(context.odcrSimulationWarningText({ code: "availabilitySet", status: "Failed" }, definitions), "Prerequisite not met: No availability set.");
  assert.match(context.odcrSimulationWarningText({ code: "billedHours", status: "Unknown" }), /real usage can be higher/);
  assert.equal(context.odcrSimulationDeployment(line({ physicalZone: null })), "Regional");
  assert.equal(context.odcrSimulationDeployment(line({ physicalZone: "unknown" })), "Unresolved");
  assert.equal(context.odcrSimulationDeployment(line({ physicalZone: "2" })), "Phy Zone 2");
});

test("the graph separates covered from uncovered usage and has a text equivalent", () => {
  const { context } = harness();
  const option = context.odcrSimulationChartOption(GRAPH, 2);
  assert.deepEqual(plain(option.series[0].data.map((point) => point[1])), [1, 2, null, 2]);
  assert.deepEqual(plain(option.series[1].data.map((point) => point[1])), [0, 1, null, 0]);
  assert.equal(option.series[0].data[1][0] - option.series[0].data[0][0], 3600000);
  assert.match(option.tooltip.formatter([{ dataIndex: 1 }]), /2026-11-16 01:00 UTC.*3.*Highest: 4/);
  assert.match(option.tooltip.formatter([{ dataIndex: 2 }]), /No complete billing data/);
  const summary = context.odcrSimulationChartSummary(GRAPH, 2);
  assert.match(summary, /^1 to 3 instances running, 2 on average, with a highest peak of 4\. 16[.,]7% of the usage is above 2 reserved\./);
  const daily = { ...GRAPH, source: "billing", intervalMinutes: 1440, peak: null };
  assert.equal(context.odcrSimulationChartOption(daily, 2).series.length, 2);
  assert.match(context.odcrSimulationChartSummary(daily, 2), /daily averages/);
  assert.match(context.odcrSimulationChartSummary({ ...daily, average: [1, 1] }, 1), /^1 instance running throughout\. 0%/);
});

test("the drawer only reads the simulation it was opened for", () => {
  // Rows are still evaluated while closing or restarting; the shared property is then null or a newer run.
  assert.ok(index.includes('x-for="simulation in odcrSimulation ? [odcrSimulation] : []" :key="simulation.key"'));
  assert.doesNotMatch(index, /\bodcrSimulation\./);
});
