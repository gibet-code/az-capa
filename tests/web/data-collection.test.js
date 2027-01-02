const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..", "..");

function setup(requestJson = async () => ({ sources: [], revision: 1 })) {
  const context = vm.createContext({
    requestJson, requestResponse: async () => {}, confirm: () => true,
    document: { activeElement: null }, setTimeout,
  });
  vm.runInContext(readFileSync(path.join(root, "web", "js", "shared", "tables.js"), "utf8"), context);
  vm.runInContext(readFileSync(path.join(root, "web", "js", "shared", "resources.js"), "utf8"), context);
  vm.runInContext(readFileSync(path.join(root, "web", "js", "features", "data-collection.js"), "utf8"), context);
  const feature = vm.runInContext("createDataCollectionFeature()", context);
  Object.assign(feature, vm.runInContext("createResourceActionsFeature()", context));
  Object.assign(feature, {
    user: { capabilities: { administer: true } }, $nextTick: (fn) => fn(),
    $refs: {}, notify() {}, loadNotifications() {},
    loadStatus: async () => {}, loadPipelines: async () => {},
  });
  return { feature, context };
}

test("projection run history distinguishes published readiness from cleanup failure", () => {
  const { feature } = setup();
  assert.equal(feature.dcRunSummaryText({
    status: "partial",
    summary: { status: "partial", publishedDataReady: true, cleanupPending: true, cleanupFailed: true },
  }), "partial; Published data ready; Cleanup failed");
});

test("maintenance tasks get their own table, wording and results", async () => {
  const { feature, context } = setup();
  feature.dcPipelines = [{ id: "zone_mapping", kind: "collection" }, { id: "run_history", kind: "maintenance", name: "Old run history" }];
  assert.deepEqual(JSON.parse(JSON.stringify(feature.dcScheduleGroups.map((group) => [group.title, group.rows.map((row) => row.id)]))),
    [["", ["zone_mapping"]], ["Maintenance", ["run_history"]]]);
  feature.dcDetailsPipeline = { maintenance: true };
  assert.equal(feature.dcRunSummaryText({ status: "completed", summary: { status: "completed", message: "Deleted 1 plan", deleted: { plans: 1 } } }), "Deleted 1 plan");
  assert.equal(feature.dcRunSummaryText({ status: "failed", summary: { error: "Storage down" } }), "error: Storage down");
  const messages = [];
  feature.notify = (text) => messages.push(text);
  context.requestResponse = async () => { throw new Error("busy"); };
  await feature.runOp("run_history", "refresh");
  assert.deepEqual(messages, ["Old run history run failed: busy"]);
});

test("a dependent is shown below its parent, which its schedule and history name", () => {
  const { feature } = setup();
  const projection = { id: "price_sheet_projection", dependsOn: "price_sheet", required: true, enabled: true, frequencySeconds: 3600 };
  feature.dcPipelines = [{ id: "price_sheet", name: "Price sheet", required: true, enabled: true, frequencySeconds: 86400 },
    { id: "activity_log", name: "Activity log" }, projection];
  const [group] = feature.dcScheduleGroups;
  assert.equal(group.rows.map((row) => row.id).join(), "price_sheet,price_sheet_projection,activity_log");
  assert.equal(feature.dcFrequencyText(group.rows[0]), "1 day(s)");
  assert.equal(feature.dcFrequencyText(projection), "After Price sheet, or every 1 hour(s)");
  assert.equal(feature.dcFrequencyText({ ...projection, frequencySeconds: 0 }), "After Price sheet");
  assert.equal(feature.dcFrequencyText({ ...projection, enabled: false }), "Manual");
  feature.openPipelineConfig(projection);
  assert.equal(feature.dcConfigDraft.parentName, "Price sheet");
  feature.dcDetailsPipeline = { id: projection.id };
  assert.equal(feature.dcTriggerText({ trigger: "dependency" }), "After Price sheet");
  assert.equal(feature.dcTriggerText({ trigger: "manual" }), "manual");
});

test("run history renders source month outcomes and cleanup without object coercion", () => {
  const { feature } = setup();
  const text = feature.dcRunSummaryText({ status: "failed", summary: {
    status: "failed", outcomes: [
      { sourceId: "example-source", month: "2026-11", status: "failed",
        message: "Collection failed. The previous data stays in use." },
    ], cleanupPending: true, cleanupFailed: false, progress: { complete: 0 },
  } });
  assert.match(text, /2026-11 — failed — Collection failed/);
  assert.match(text, /Cleanup pending/);
  assert.doesNotMatch(text, /\[object Object\]/);
  assert.equal(feature.dcRunSummaryText({ status: "completed", summary: { rows: 0 } }), "rows: 0");
});

test("Business Context history shows field names, reasons and retained values", () => {
  const { feature } = setup();
  assert.equal(feature.dcRunSummaryText({ status: "failed", summary: {
    status: "failed", outcomes: [
      { fieldKey: "organization", source: "Organization", status: "failed",
        message: "Subscription inventory could not be loaded." },
      { fieldKey: "business_unit", source: "Business Unit", status: "stale",
        message: "Source resolution failed. The previous data stays in use." },
    ],
  } }), "failed; Organization — failed — Subscription inventory could not be loaded.; Business Unit — stale — Source resolution failed. The previous data stays in use.");
});

test("shared storage sizes use decimal units and at most one decimal at boundaries", () => {
  const { context } = setup();
  for (const [bytes, expected] of [
    [0, "0 B"], [1, "1 B"], [999, "999 B"], [1000, "1 KB"], [1050, "1.1 KB"],
    [999949, "999.9 KB"], [999950, "1 MB"], [1000000, "1 MB"],
    [142600000, "142.6 MB"], [1000000000, "1 GB"], [1200000000000, "1.2 TB"],
    [1000000000000000, "1000 TB"],
  ]) {
    assert.equal(context.formatStorageSize(bytes), expected, String(bytes));
  }
  for (const value of [undefined, null, -1, NaN, Infinity, "1000", true]) {
    assert.equal(context.formatStorageSize(value), "size unavailable");
  }
});

test("progress displays backend labels verbatim without parsing bytes or changing percentages", () => {
  const { feature } = setup();
  const expected = "Synthetic, October 2026: converting part 1 of 2, 2.1 GB of 4.9 GB";
  const progress = { complete: 0.24, label: expected };
  const display = feature.collectorStatusDisplay(true, null, progress);
  assert.equal(display.title, expected);
  assert.equal(display.text, "Running - 24%");
  assert.equal(feature.dcRunSummaryText({ status: "running", progress }), expected);
  assert.equal(progress.label, expected);
  for (const label of ["Synthetic: waiting for Azure to prepare the report", "Synthetic: 2147542929 of 4882449908 bytes"]) {
    assert.equal(feature.collectorStatusDisplay(true, null, { label }).title, label);
    assert.equal(feature.dcRunSummaryText({ status: "running", progress: { label } }), label);
  }
  assert.equal(feature.dcRunSummaryText({ status: "running" }), "In progress");
});

const TARGETS = [
  { id: "one", label: "One", bytes: 30, children: [{ id: "one/2026-10", label: "October 2026", bytes: 10 }, { id: "one/2026-11", label: "November 2026", bytes: 20 }] },
  { id: "two", label: "Two", bytes: 5, children: [{ id: "two/2026-11", label: "November 2026", bytes: 5 }] },
];

async function openedFlush(only) {
  const { feature, context } = setup(async (url) => {
    assert.equal(url, "/api/data-collection/cost_details/flush-targets");
    return { targets: JSON.parse(JSON.stringify(TARGETS)) };
  });
  const sent = [];
  context.requestResponse = async (url, options) => { sent.push([url, JSON.parse(options.body)]); };
  await feature.openFlush({ id: "cost_details", name: "Cost details" }, only);
  return { feature, context, sent };
}

test("flush sends whole targets or single children, and never more than what is listed", async () => {
  const { feature, sent } = await openedFlush();
  const [one, two] = feature.dcFlush.targets;
  await feature.submitFlush();
  assert.deepEqual(sent, [], "nothing selected");
  feature.dcFlushToggle([one.children[1]], true);
  assert.equal(feature.dcFlushState([one]), "some");
  feature.dcFlushToggle([two], true);
  assert.equal(feature.dcFlushBytes, 25);
  assert.deepEqual(JSON.parse(JSON.stringify(feature.dcFlushBody())), { targets: ["one/2026-11", "two"] });
  feature.dcFlushToggle([one], true);
  assert.equal(feature.dcFlushState(feature.dcFlush.targets), "all");
  await feature.submitFlush();
  assert.deepEqual(sent, [["/api/data-collection/cost_details/flush", { targets: ["one", "two"] }]]);
  assert.equal(feature.dcFlushOpen, false);
});

test("a panel limited to one source never flushes the others", async () => {
  const { feature, sent } = await openedFlush("two");
  assert.equal(feature.dcFlush.targets.length, 1);
  feature.dcFlushToggle(feature.dcFlush.targets, true);
  await feature.submitFlush();
  assert.deepEqual(sent[0][1], { targets: ["two"] });
});

test("a refused flush keeps the panel and its selection open", async () => {
  const { feature, context } = await openedFlush();
  context.requestResponse = async () => { throw new Error("Operation busy"); };
  feature.dcFlushToggle([feature.dcFlush.targets[1]], true);
  await feature.submitFlush();
  assert.equal(feature.dcFlushOpen, true);
  assert.equal(feature.dcFlush.busy, false);
  assert.equal(feature.dcFlushState(feature.dcFlush.targets), "some");
});

test("unreadable stored data can still be flushed entirely, after confirmation", async () => {
  const { feature, context } = setup(async () => { throw new Error("Flush all sources"); });
  const sent = [];
  context.requestResponse = async (url, options) => { sent.push(JSON.parse(options.body)); };
  await feature.openFlush({ id: "cost_details", name: "Cost details" });
  assert.equal(feature.dcFlush.error, "Flush all sources");
  context.confirm = () => false;
  await feature.submitFlush(true);
  assert.deepEqual(sent, []);
  context.confirm = () => true;
  await feature.submitFlush(true);
  assert.deepEqual(sent, [{}]);
  await feature.openFlush({ id: "cost_details", name: "Cost details" }, "two");
  await feature.submitFlush(true);
  assert.deepEqual(sent, [{}], "a panel limited to one source never flushes everything");
});

test("a finished flush leaves a panel opened meanwhile", async () => {
  const { feature, context } = await openedFlush("one");
  let finish;
  context.requestResponse = () => new Promise((resolve) => { finish = resolve; });
  feature.dcFlushToggle(feature.dcFlush.targets, true);
  const flush = feature.submitFlush();
  feature.closeFlush();
  await feature.openFlush({ id: "cost_details", name: "Cost details" }, "two");
  finish();
  await flush;
  assert.equal(feature.dcFlushOpen, true);
  assert.equal(feature.dcFlush.only, "two");
});

test("targets of a closed panel never appear in the next one", async () => {
  const answers = [];
  const { feature } = setup(() => new Promise((resolve) => { answers.push(resolve); }));
  const first = feature.openFlush({ id: "cost_details", name: "Cost details" });
  feature.closeFlush();
  const second = feature.openFlush({ id: "cost_details", name: "Cost details" }, "two");
  answers[1]({ targets: TARGETS });
  answers[0]({ targets: TARGETS });
  await Promise.all([first, second]);
  assert.deepEqual(feature.dcFlush.targets.map((target) => target.id).join(), "two");
});

test("pipelines without targets keep the simple confirmation", () => {
  const { feature } = setup();
  const calls = [];
  feature.openFlush = () => calls.push("panel");
  feature.confirmFlush = () => calls.push("confirm");
  feature.requestFlush({ supportsFlushTargets: true });
  feature.requestFlush({ supportsFlushTargets: false });
  assert.deepEqual(calls, ["panel", "confirm"]);
});

test("Business Context flush says when a manual refresh is needed", () => {
  const { feature, context } = setup();
  const questions = [];
  context.confirm = (text) => { questions.push(text); return false; };
  feature.confirmFlush({ id: "subscription_context", name: "Business context" });
  feature.confirmFlush({ id: "zone_mapping", name: "Zone mapping" });
  assert.match(questions[0], /unless every enabled field uses a mapping file\. In that case, run Refresh\.$/);
  assert.match(questions[1], /the next run repopulates it\.$/);
});

test("flush panel keeps keyboard focus inside and closes on Escape", async () => {
  const { feature, context } = await openedFlush();
  const focused = [];
  const node = (name) => ({ name, focus() { focused.push(name); }, getClientRects: () => [1] });
  const first = node("first"), last = node("last");
  const press = (key, shiftKey = false) => feature.dcFlushKeydown({
    key, shiftKey, currentTarget: { querySelectorAll: () => [first, last] }, preventDefault() {}, stopPropagation() {},
  });
  context.document.activeElement = last;
  press("Tab");
  context.document.activeElement = first;
  press("Tab", true);
  assert.deepEqual(focused, ["first", "last"]);
  press("Escape");
  assert.equal(feature.dcFlushOpen, false);
});
