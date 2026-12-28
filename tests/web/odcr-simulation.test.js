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
    window: { location: { hash: "#/odcr/coverage" }, innerHeight: 900, innerWidth: 1200 },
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

test("step hints compare each value before and after, and say whether the change is good", () => {
  const { context } = harness();
  const impact = (quantity, delta, value = line()) => {
    const { title, items } = context.odcrSimulationImpact(value, quantity, delta);
    return { title, items: plain(items.map((item) => [item.label, item.from, item.to, item.up, item.good])) };
  };
  const text = (value) => String(value).replace(",", ".");
  const added = impact(2, 1);
  assert.equal(added.title, "Add reservation 3, used 50% of the time");
  assert.deepEqual(added.items.slice(0, 4).map((item) => item.map((value) => (typeof value === "string" ? text(value) : value))), [
    ["Covered", "79.6%", "100%", true, true], ["Uncovered hours a month", "360", "0", false, true],
    ["Usage", "97.5%", "81.7%", false, false], ["Unused hours a month", "36", "396", true, false],
  ]);
  assert.match(text(added.items[4][1]), /3\.60/);
  assert.match(text(added.items[4][2]), /39\.60/);
  assert.deepEqual(added.items[4].slice(3), [true, false]);
  const removed = impact(2, -1);
  assert.equal(removed.title, "Remove reservation 2, used 95% of the time");
  assert.deepEqual(removed.items.map((item) => item[4]), [false, false, true, true, true]);
  // Nothing left to cover: only waste grows.
  assert.deepEqual(impact(3, 1).items.map((item) => item[4]), [null, null, false, false, false]);
  assert.deepEqual(impact(2, 1, line({ rates: [] })).items[4].slice(1), ["Not available", "Not available", null, null]);
  assert.deepEqual(impact(1, -1).items[2].slice(1), ["100%", "—", null, null], "no reservation has no usage, neither good nor bad");
  assert.deepEqual(impact(0, -1), { title: "No reservation to remove.", items: [] });
  assert.match(context.odcrSimulationImpactText(line(), 3, 1), /^Add reservation 4, used 0% of the time\. Covered stays 100%\. .*Unused hours a month from 396 to 1.?116\./);
});

test("totals keep currencies apart and say when a price is missing", () => {
  const { context } = harness();
  const lines = [line(), line({ lineId: "two", rates: [{ currency: "USD", hourly: 1 }] }), line({ lineId: "three", rates: [] })];
  const totals = (quantities) => plain(context.odcrSimulationTotals(lines, quantities));
  const all = totals({ one: 2, two: 2, three: 2 });
  assert.equal(all.quantity, 6);
  assert.equal(Math.round(all.uncoveredHours), 1080);
  assert.deepEqual(all.costs.map((cost) => [cost.currency, Math.round(cost.amount * 100) / 100]), [["EUR", 3.6], ["USD", 36]]);
  assert.equal(all.unpriced, 1);
  assert.equal(Math.round(all.covered * 1000), 796);
  assert.equal(all.lowLines, 3);
  assert.equal(totals({ one: 3, two: 3, three: 2 }).lowLines, 1, "a good average still reports the weak line");
  assert.equal(totals({ one: 2, two: 2, three: 0 }).unpriced, 0);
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

test("the graph separates covered from uncovered usage and explains each day in hours", () => {
  const { context } = harness();
  const hourly = { ...GRAPH, average: [1, 3, ...Array(22).fill(0), ...Array(24).fill(null)], peak: [1, 4, ...Array(22).fill(0), ...Array(24).fill(null)] };
  const option = context.odcrSimulationChartOption(hourly, 2);
  const named = (name, from = option) => plain(from.series.find((series) => series.name === name).data.map((point) => point[1]));
  assert.deepEqual(named("Covered").slice(0, 3), [1, 2, null]);
  assert.deepEqual(named("Not covered").slice(0, 3), [null, 1, null], "nothing is drawn where everything is covered");
  const tip = (index, from = option) => from.tooltip.formatter([{ dataIndex: index }]);
  assert.match(tip(1), /Mon,? 16 Nov.*4 hours running.*1 hour not covered.*At 01:00 UTC.*3 running on average.*4 at most/);
  assert.match(tip(30), /Tue,? 17 Nov.*No complete billing data/);
  assert.match(context.odcrSimulationChartSummary(hourly, 2),
    /^Ran every day, 0[.,]2 on average, up to 4 at once\. With 2 reserved, there are uncovered hours every day, up to 1 hour in a day \(Mon,? 16 Nov\)\. Based on Azure/);

  const daily = { lineId: "one", start: "2026-11-16", intervalMinutes: 1440, source: "billing", average: [0, 0.0125, 0, 0.0008], peak: null };
  const tiny = context.odcrSimulationChartOption(daily, 0);
  assert.match(tip(1, tiny), /0[.,]3 hours running.*0[.,]3 hours not covered$/, "small usage never reads as 0");
  assert.match(tip(3, tiny), /<0[.,]1 hours running/);
  assert.match(tip(0, tiny), /0 hours running$/);
  assert.match(tip(1, context.odcrSimulationChartOption(daily, 1)), /All covered$/);
  assert.match(context.odcrSimulationChartSummary(daily, 0), /^Ran on 2 of 4 days\. With 0 reserved, there are uncovered hours on 1 of 4 days, up to 0[.,]3 hours in a day \(Tue,? 17 Nov\)/);
  assert.match(context.odcrSimulationChartSummary(daily, 1), /With 1 reserved, all of it is covered\./);
  assert.match(context.odcrSimulationChartSummary({ ...daily, average: [0, 0] }, 0), /^Nothing ran/);
});

test("changing how reservations are shared rebuilds the list, asks before losing edits and ignores late answers", async () => {
  const { root, context, calls } = harness();
  const vm = (name, sub) => ({ ...ROW, id: ROW.id.replace("/s/", `/${sub}/`) + name, name, location: "westeurope", subscriptionId: sub.toUpperCase(), subscriptionName: `Sub ${sub}` });
  const rows = [vm("a", "s1"), vm("b", "s2")];
  await root.openOdcrSimulation(rows);
  assert.equal(root.odcrSimulation.regions[0].lines[0].owner, null);
  const pending = {};
  const original = context.requestJson;
  context.requestJson = (url, options) => url.includes("shopping-list")
    ? new Promise((resolve, reject) => { pending[url.split("sharing=")[1]] = { resolve, reject }; }) : original(url, options);
  const answers = [];
  context.confirm = (text) => { answers.push(text); return answers.length > 1; };
  root.changeOdcrSimulationQuantity(root.odcrSimulation.result.lines[0], 1);
  const select = { value: "none" };
  await root.changeOdcrSimulationSharing(select);
  assert.equal(select.value, "all", "refusing keeps the option and the edits");
  assert.equal(root.odcrSimulationEdited, true);

  const late = root.changeOdcrSimulationSharing({ value: "none" });
  assert.equal(root.odcrSimulation.pendingSharing, "none");
  const latest = root.changeOdcrSimulationSharing({ value: "subscription" });
  pending.subscription.resolve(result(line({ lineId: "x", subscriptionId: "s1" }), line({ lineId: "y", subscriptionId: "s2" })));
  await latest;
  pending.none.resolve(result());
  await late;
  assert.deepEqual([root.odcrSimulation.sharing, root.odcrSimulation.pendingSharing, root.odcrSimulationEdited], ["subscription", "", false]);
  assert.deepEqual(plain(root.odcrSimulation.regions[0].lines.map((item) => [item.owner.name, item.owner.icon])),
    [["Sub s1", "icons/subscription.svg"], ["Sub s2", "icons/subscription.svg"]]);
  await root.toggleOdcrSimulationLine(root.odcrSimulation.result.lines[1]);
  assert.match(calls.at(-1)[1], /running-count\?sharing=subscription&lineId=y$/);

  const failing = root.changeOdcrSimulationSharing({ value: "none" });
  pending.none.reject(new Error("Down"));
  await failing;
  assert.equal(root.odcrSimulation.sharing, "subscription", "a failure keeps the current list");
  assert.match(root.odcrSimulation.sharingError, /Down/);
  const named = root.changeOdcrSimulationSharing({ value: "none" });
  pending.none.resolve(result(line({ subscriptionId: "s2", resourceId: rows[1].id })));
  await named;
  assert.deepEqual(plain(root.odcrSimulation.regions[0].lines[0].owner), { name: "b", icon: "icons/virtual-machine.svg", type: context.coverageResourceTypeLabel(ROW) });
});

test("each region shows 50 lines at a time while totals count them all", async () => {
  const lines = Array.from({ length: 120 }, (_, index) => line({ lineId: `l${index}` }));
  const { root } = harness({ list: result(...lines, line({ lineId: "other", location: "northeurope" })) });
  await root.openOdcrSimulation([ROW]);
  const [region, small] = root.odcrSimulation.regions;
  const shown = () => root.odcrSimulationShownLines(region).length;
  assert.deepEqual([shown(), root.odcrSimulationShownLines(small).length], [50, 1]);
  assert.equal(root.odcrSimulationTotal.quantity, 242);
  root.showMoreOdcrSimulationLines(region);
  assert.equal(shown(), 100);
  root.showMoreOdcrSimulationLines(region);
  assert.equal(shown(), 120);
});

test("a line used by more subscriptions than Azure can share with is flagged", async () => {
  const used = (count) => line({
    contributions: [{ kind: "shared", slots: 1, resourceIds: Array.from({ length: count - 1 }, (_, index) => `/subscriptions/s${index}/x`) }],
    tooLittleHistory: ["/subscriptions/last/x", "/subscriptions/s0/y"],
  });
  const { root, context } = harness({ list: result(used(102)) });
  assert.equal(context.odcrSimulationSharingWarning(used(101)), "", "the owner isn't one of the 100");
  await root.openOdcrSimulation([ROW]);
  assert.match(root.odcrSimulationSharingWarning, /^1 line needs more than the 100/);
  assert.match(context.odcrSimulationLineNotes(root.odcrSimulation.result.lines[0])[0], /^Used by 102 subscriptions/);
});

test("resources with reserved capacity are announced first, unless they are excluded", async () => {
  const backed = (name, count) => ({ ...ROW, id: ROW.id + name, name, protection: { backedInstanceCount: count } });
  const rows = [backed("full", 1), backed("none", 0), backed("unknown", null), backed("spot", 1)];
  const list = { ...result(line()), excluded: [{ reason: "spot", resourceIds: [rows[3].id] }] };
  const { root } = harness({ list });
  await root.openOdcrSimulation(rows);
  assert.deepEqual(plain(root.odcrSimulation.notices).map((item) => [item.text, item.resources.map((resource) => resource.name)]), [
    ["1 resource already has reserved capacity. Existing reservations are not deducted.", ["full"]],
    ["1 excluded: Spot, which can't use capacity reservations", ["spot"]],
  ]);
  await root.openOdcrSimulation([rows[1]]);
  assert.equal(root.odcrSimulation.notices.some((item) => item.key === "backed"), false);
});

test("Coverage plans one row, the selection or every filtered resource", () => {
  const { root } = harness();
  const rows = Array.from({ length: 3 }, (_, index) => ({ ...ROW, id: `${ROW.id}${index}` }));
  root.vms = rows;
  root.filteredVms = rows.slice(0, 2);
  root.vmMetadata = { odcrRequirements: { definitions: ["definition"] } };
  root.$refs = { copyMenu: { querySelector: () => null, focus() {} } };
  const opened = [];
  root.openOdcrSimulation = (resources, trigger, definitions) => opened.push([resources.map((row) => row.id), plain(definitions)]);
  const menu = () => {
    root.openOdcrSimulationMenu({ getBoundingClientRect: () => ({ left: 100, right: 180, top: 10, bottom: 40 }) });
    const { items, left } = root.copyMenu;
    root.closeCopyMenu(false);
    return { items, left, state: Array.from(items, (item) => [item.label, item.disabled]) };
  };
  let opening = menu();
  assert.equal(opening.left, 100, "the menu starts under its button");
  assert.deepEqual(opening.state, [["All filtered resources (2)", false], ["Selected resources (0)", true]]);
  opening.items[0].action();
  root.setVmSelected(rows[2], true);
  opening = menu();
  assert.deepEqual(opening.state[1], ["Selected resources (1)", false]);
  opening.items[1].action();
  root.simulateOdcrResources([rows[1]]);
  assert.deepEqual(opened.map(([ids]) => [...ids]), [[rows[0].id, rows[1].id], [rows[2].id], [rows[1].id]]);
  assert.deepEqual(opened[0][1], ["definition"]);
});

test("leaving Coverage discards the open plan", async () => {
  const { root, context, calls } = harness();
  root.identityResolved = true;
  root.user.capabilities = { useOdcr: true, administer: true };
  root.featureSnapshot = { odcr: true, allocation_events: true };
  root.loadVms = root.loadOdcrUsage = root.loadAllocationEventVms = async () => {};
  for (const leave of [() => root.selectOdcrTab("usage"), () => { context.window.location.hash = "#/allocation-events"; root.applyRoute(); }]) {
    context.window.location.hash = "#/odcr/coverage";
    root.applyRoute();
    await root.openOdcrSimulation([ROW]);
    assert(root.odcrSimulation);
    leave();
    assert.equal(root.odcrSimulation, null);
    assert.deepEqual(calls.at(-1), ["DELETE", "/api/odcr/simulations/sim"]);
  }
});

test("a scope change on Usage can't publish the previous scope's Coverage or Usage", async () => {
  const { root, context } = harness();
  const pending = [];
  context.requestJson = (url, options) => new Promise((resolve) => pending.push({ url, options, resolve }));
  const old = [root.loadVms(), root.loadOdcrUsage()];
  root.page = "vm";
  root.odcrTab = "usage";
  root.commitGlobalScope({ subscriptionIds: ["new"], locations: null, contextFilters: [] });
  assert(pending.slice(0, 2).every((request) => request.options.signal.aborted));
  const { coverage, usage } = generateFixtures();
  pending[0].resolve(coverage);
  pending[1].resolve(usage);
  await Promise.all(old);
  assert.deepEqual([root.vmsLoaded, root.vms.length, root.odcrUsageRows.length], [false, 0, 0]);
  assert.deepEqual(JSON.parse(pending[2].options.body).subscriptionIds, ["new"]);
});

test("the drawer only reads the simulation it was opened for", () => {
  // Rows are still evaluated while closing or restarting; the shared property is then null or a newer run.
  assert.ok(index.includes('x-for="simulation in odcrSimulation ? [odcrSimulation] : []" :key="simulation.key"'));
  assert.doesNotMatch(index, /\bodcrSimulation\./);
  // Alpine runs a nested list once per update, so a kept section would show the previous option's lines.
  assert.ok(index.includes('x-for="region in simulation.regions" :key="simulation.sharing + region.location"'));
});
