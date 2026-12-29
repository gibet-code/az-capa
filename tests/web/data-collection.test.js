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
    $refs: { dcSourcesClose: { focus() {} } }, notify() {},
    loadStatus: async () => {}, loadPipelines: async () => {},
  });
  return { feature, context };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, no) => { resolve = ok; reject = no; });
  return { promise, resolve, reject };
}

const source = () => ({
  sourceId: "example-source", displayName: "Example", enabled: true,
  access: { status: "unverified", roles: [] }, data: { hasData: true, coverage: [] },
});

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

test("settings ignores stale responses across close and reopen and restores opener focus", async () => {
  const first = deferred(), second = deferred();
  let calls = 0, focused = 0;
  const { feature } = setup(() => ++calls === 1 ? first.promise : second.promise);
  const opener = { focus() { focused++; } };
  const old = feature.openCostDetailsSettings(opener);
  feature.closeCostDetailsSettings();
  const current = feature.openCostDetailsSettings(opener);
  second.resolve({ revision: 2, sources: [] });
  await current;
  first.resolve({ revision: 1, sources: [source()] });
  await old;
  assert.equal(feature.dcSources.revision, 2);
  assert.equal(feature.dcSources.sources.length, 0);
  assert.equal(focused, 1);
});

test("source toggle sends revision, preserves state on failure, and disables offline", async () => {
  let payload, fail = false;
  const { feature } = setup(async (url, options) => {
    payload = JSON.parse(options.body);
    if (fail) throw new Error("Settings changed. Reload before saving.");
    return { revision: 4, enabled: false };
  });
  const row = source();
  feature.dcSourcesOpen = true;
  feature.dcSources = { revision: 3, sources: [row] };
  await feature.toggleCostDetailsSource(row, false);
  assert.deepEqual(payload, { sourceId: "example-source", enabled: false, expectedRevision: 3 });
  assert.equal(feature.dcSources.revision, 4);
  assert.equal(row.enabled, false);
  fail = true;
  await feature.toggleCostDetailsSource(row, true);
  assert.match(feature.dcSourcesError, /Reload/);
  assert.equal(row.enabled, false);
  assert.equal(feature.dcSourcesBusy, "");
});

test("pending toggle remains busy, blocks repeat submissions and clears on success or failure", async () => {
  for (const fail of [false, true]) {
    const pending = deferred();
    let calls = 0;
    const { feature } = setup(() => { calls++; return pending.promise; });
    const row = source();
    row.enabled = false;
    feature.dcSourcesOpen = true;
    feature.dcSources = { revision: 3, sources: [row] };
    const save = feature.toggleCostDetailsSource(row, true);
    assert.equal(feature.dcSourcesBusy, row.sourceId);
    assert.equal(row.enabled, false);
    await feature.toggleCostDetailsSource(row, true);
    assert.equal(calls, 1);
    if (fail) pending.reject(new Error("Source update unavailable"));
    else pending.resolve({ revision: 4, enabled: true });
    await save;
    assert.equal(feature.dcSourcesBusy, "");
    assert.equal(row.enabled, !fail);
    assert.equal(feature.dcSourcesError, fail ? "Source update unavailable" : "");
  }
});

test("run history renders source month outcomes and cleanup without object coercion", () => {
  const { feature } = setup();
  const text = feature.dcRunSummaryText({ status: "failed", summary: {
    status: "failed", outcomes: [
      { sourceId: "example-source", month: "2026-11", status: "failed",
        message: "Acquisition failed; previous committed data retained." },
    ], cleanupPending: true, cleanupFailed: false, progress: { complete: 0 },
  } });
  assert.match(text, /2026-11 — failed — Acquisition failed/);
  assert.match(text, /Cleanup pending/);
  assert.doesNotMatch(text, /\[object Object\]/);
  assert.equal(feature.dcRunSummaryText({ status: "completed", summary: { rows: 0 } }), "rows: 0");
});

test("toggle response cannot modify a reopened settings drawer", async () => {
  const pending = deferred();
  const { feature } = setup(() => pending.promise);
  const row = source();
  feature.dcSourcesOpen = true;
  feature.dcSources = { revision: 3, sources: [row] };
  const save = feature.toggleCostDetailsSource(row, false);
  feature.closeCostDetailsSettings();
  feature.dcSourcesOpen = true;
  feature.dcSources = { revision: 9, sources: [] };
  pending.resolve({ revision: 4, enabled: false });
  await save;
  assert.equal(feature.dcSources.revision, 9);
  assert.equal(row.enabled, true);
});

test("source flush sends only its target, leaves enablement unchanged and shows failure", async () => {
  const { feature, context } = setup();
  let payload, fail = false;
  context.requestResponse = async (url, options) => {
    assert.equal(url, "/api/data-collection/cost_details/flush");
    payload = JSON.parse(options.body);
    if (fail) throw new Error("Operation busy");
  };
  feature.dcSourcesOpen = true;
  const row = source();
  await feature.flushCostDetailsSource(row);
  assert.deepEqual(payload, { sourceId: "example-source" });
  assert.equal(row.enabled, true);
  assert.equal(row.data.hasData, true);
  fail = true;
  await feature.flushCostDetailsSource(row);
  assert.equal(feature.dcSourcesError, "Operation busy");
});

test("failed discovery is an error, not empty success, and no-admin cannot load", async () => {
  let calls = 0;
  const { feature } = setup(async () => { calls++; throw new Error("Discovery unavailable"); });
  await feature.openCostDetailsSettings({ focus() {} });
  assert.equal(feature.dcSources, null);
  assert.equal(feature.dcSourcesError, "Discovery unavailable");
  feature.user.capabilities.administer = false;
  await feature.openCostDetailsSettings();
  await feature.loadCostDetailsSettings();
  assert.equal(calls, 1);
});

test("coverage preserves gaps, exact role origins and access fallback", () => {
  const { feature } = setup();
  const row = source();
  assert.equal(feature.dcSourceAccess(row), "Access unverified");
  row.access = { status: "readable", roles: [{ name: "Billing account reader", scope: "/example", inherited: true }] };
  assert.equal(feature.dcSourceAccess(row), "Billing account reader (inherited) — /example");
  row.data.coverage = [{ start: "2026-10-01", end: "2026-10-31" }, { start: "2026-12-01", end: "2026-12-15" }];
  assert.equal(feature.dcSourceCoverage(row), "2026-10-01 – 2026-10-31; 2026-12-01 – 2026-12-15 (size unavailable)");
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
  const prefix = "Estimated workflow completion - Synthetic - 2026-10 - Conversion - part 1/1";
  const expected = `${prefix} - 2.1 GB / 4.9 GB`;
  const progress = { complete: 0.24, label: expected };
  const display = feature.collectorStatusDisplay(true, null, progress);
  assert.equal(display.title, expected);
  assert.equal(display.text, "Running - 24%");
  assert.equal(feature.dcRunSummaryText({ status: "running", progress }), expected);
  assert.equal(progress.label, expected);
  for (const label of ["Preparation - pending", "Download - throttled; retry in 30s",
    `${prefix} - 0 B / 1 KB`, `${prefix} - 2147542929 / 4882449908 bytes`]) {
    assert.equal(feature.collectorStatusDisplay(true, null, { label }).title, label);
    assert.equal(feature.dcRunSummaryText({ status: "running", progress: { label } }), label);
  }
  assert.equal(feature.dcRunSummaryText({ status: "running" }), "In progress");
});

test("retained details append one size while preserving no data and empty report text", () => {
  const { feature } = setup();
  const row = source();
  row.data.coverage = [{ start: "2026-11-01", end: "2026-11-30" }];
  row.data.parquetBytes = 142600000;
  assert.equal(feature.dcSourceCoverage(row), "2026-11-01 – 2026-11-30 (142.6 MB)");
  row.data.parquetBytes = 0;
  assert.equal(feature.dcSourceCoverage(row), "2026-11-01 – 2026-11-30 (0 B)");
  row.data.parquetBytes = null;
  assert.equal(feature.dcSourceCoverage(row), "2026-11-01 – 2026-11-30 (size unavailable)");
  row.data.coverage = [];
  row.data.parquetBytes = 0;
  assert.equal(feature.dcSourceCoverage(row), "Committed empty report (0 B)");
  row.data.hasData = false;
  assert.equal(feature.dcSourceCoverage(row), "No data");
  row.data.parquetBytes = null;
  assert.equal(feature.dcSourceCoverage(row), "No data");
  delete row.data;
  assert.equal(feature.dcSourceCoverage(row), "No data");
});

test("unknown MCA roles stay informational even with readable access", () => {
  const { feature } = setup();
  const row = source();
  row.agreementType = "MicrosoftCustomerAgreement";
  row.access.status = "readable";
  assert.equal(feature.dcSourceRole(row), "Unknown");
  row.access.roles = [{ name: "Billing account reader", scope: "/example", inherited: true }];
  assert.equal(feature.dcSourceRole(row), "Billing account reader (inherited)");
  assert.match(feature.dcSourceAccess(row), /\/example/);
  row.access.status = "denied";
  assert.equal(feature.dcSourceRole(row), "Access denied");
  assert.equal(feature.dcSourceAccess(row), "Access denied");
});

test("source warnings give next steps without repeating role or retention information", () => {
  const { feature } = setup();
  const row = source();
  row.agreementType = "MicrosoftCustomerAgreement";
  assert.equal(feature.dcSourceRole(row), "Unknown");
  assert.match(feature.dcSourceAccessWarning(row), /permissions.*reload/);
  assert.doesNotMatch(feature.dcSourceAccessWarning(row), /could not be verified|Retained data/);
  row.access.status = "denied";
  assert.match(feature.dcSourceAccessWarning(row), /Restore.*billing access/);
  assert.doesNotMatch(feature.dcSourceAccessWarning(row), /denied|Retained data/);
  row.data.hasData = false;
  assert.doesNotMatch(feature.dcSourceAccessWarning(row), /Retained data remains available/);
  row.access.status = "readable";
  assert.match(feature.dcSourceAccessWarning(row), /Collection can proceed/);
  row.access.roles = [{ name: "Billing profile reader", scope: "/example", inherited: false }];
  assert.equal(feature.dcSourceAccessWarning(row), "");
  row.access.roles = [];
  row.agreementType = "EnterpriseAgreement";
  assert.equal(feature.dcSourceAccessWarning(row), "");
});

test("discovery notices omit only access issues already represented by source rows", () => {
  const { feature } = setup();
  const row = source();
  const covered = { code: "access_unverified", sourceId: row.sourceId };
  const unlisted = { code: "access_unverified", sourceId: "other-source" };
  const failed = { code: "profiles_unavailable", scope: "/example" };
  feature.dcSources = { sources: [row], discovery: { issues: [covered, unlisted, failed] } };
  assert.deepEqual(feature.dcSourceDiscoveryIssues(), [unlisted, failed]);
  feature.dcSources.sources = [];
  assert.deepEqual(feature.dcSourceDiscoveryIssues(), [covered, unlisted, failed]);
  feature.dcSources = null;
  assert.equal(feature.dcSourceDiscoveryIssues().length, 0);
});

test("shared menu invokes only the selected source flush and preserves copy actions", async () => {
  const { feature } = setup();
  const row = source();
  let flushed, copied;
  feature.flushCostDetailsSource = async (target) => { flushed = target; };
  feature.copyText = async (value, label) => { copied = { value, label }; };
  const actions = feature.dcSourceActions(row);
  assert.equal(actions.length, 1);
  assert.equal(actions[0].label, "Flush");
  assert.equal(feature.actionMenuTrigger(actions, row.displayName)["aria-label"], "Actions for Example");
  await feature.copyMenuItem(actions[0]);
  assert.equal(flushed, row);
  assert.equal(copied, undefined);
  await feature.copyMenuItem({ label: "resource ID", value: "/example" });
  assert.deepEqual(copied, { value: "/example", label: "Resource ID" });
  row.data.hasData = false;
  flushed = null;
  await feature.copyMenuItem(feature.dcSourceActions(row)[0]);
  assert.equal(flushed, null);
});

test("Escape dismisses the shared menu before closing the drawer", () => {
  const { feature } = setup();
  let focused = 0;
  feature.dcSourcesOpen = true;
  feature.copyMenu = { trigger: { isConnected: true, focus() { focused++; } } };
  feature.dcSourcesKeydown({ key: "Escape", preventDefault() {}, stopPropagation() {} });
  assert.equal(feature.copyMenu, null);
  assert.equal(feature.dcSourcesOpen, true);
  assert.equal(focused, 1);
  feature.dcSourcesKeydown({ key: "Escape", preventDefault() {}, stopPropagation() {} });
  assert.equal(feature.dcSourcesOpen, false);
});

test("keyboard tab wraps inside dialog and Escape closes", () => {
  const { feature, context } = setup();
  feature.dcSourcesOpen = true;
  let firstFocused = 0, lastFocused = 0, prevented = 0;
  const first = { focus() { firstFocused++; }, getClientRects() { return [1]; } };
  const last = { focus() { lastFocused++; }, getClientRects() { return [1]; } };
  const currentTarget = { querySelectorAll: () => [first, last] };
  context.document.activeElement = last;
  feature.dcSourcesKeydown({ key: "Tab", currentTarget, preventDefault() { prevented++; } });
  context.document.activeElement = first;
  feature.dcSourcesKeydown({ key: "Tab", shiftKey: true, currentTarget, preventDefault() { prevented++; } });
  assert.equal(firstFocused, 1);
  assert.equal(lastFocused, 1);
  assert.equal(prevented, 2);
  feature.dcSourcesOpen = true;
  feature.dcSourcesKeydown({ key: "Escape", preventDefault() {}, stopPropagation() {} });
  assert.equal(feature.dcSourcesOpen, false);
});

test("reload restores focus after disabling the active control moved focus outside the drawer", async () => {
  const pending = deferred();
  const { feature, context } = setup(() => pending.promise);
  let restored = 0;
  const control = { isConnected: true, disabled: false, focus() { restored++; } };
  feature.dcSourcesOpen = true;
  feature.$refs.dcSourcesDialog = { contains: (element) => element === control };
  context.document.activeElement = control;
  const load = feature.loadCostDetailsSettings();
  context.document.activeElement = null;
  pending.resolve({ revision: 1, sources: [] });
  await load;
  assert.equal(restored, 1);
});
