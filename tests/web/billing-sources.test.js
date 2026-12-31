const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..", "..");

function setup(requestJson) {
  const context = vm.createContext({ requestJson });
  for (const file of ["shared/resources.js", "features/billing-sources.js"]) {
    vm.runInContext(readFileSync(path.join(root, "web", "js", file), "utf8"), context);
  }
  const feature = vm.runInContext("createBillingSourcesFeature()", context);
  return Object.assign(feature, { user: { capabilities: { administer: true } }, closeCopyMenu() {} });
}

const source = (values = {}) => ({
  sourceId: "example/source", displayName: "Example", enabled: true,
  access: { status: "readable", roles: [] }, data: { costDetails: null }, ...values,
});

test("only the latest load is shown, and a failure keeps the previous list", async () => {
  const answers = [];
  const feature = setup(() => new Promise((resolve, reject) => { answers.push({ resolve, reject }); }));
  const first = feature.loadBillingSources(), second = feature.loadBillingSources();
  answers[1].resolve({ revision: 2, sources: [] });
  answers[0].resolve({ revision: 1, sources: [source()] });
  await Promise.all([first, second]);
  assert.equal(feature.billingSources.revision, 2);
  const failed = feature.loadBillingSources();
  answers[2].reject(new Error("Discovery unavailable"));
  await failed;
  assert.equal(feature.billingSourcesError, "Discovery unavailable");
  assert.equal(feature.billingSources.revision, 2);
  assert.equal(feature.billingSourcesLoading, false);
});

test("toggle sends the revision, runs once at a time and keeps its state on failure", async () => {
  const calls = [];
  const feature = setup((url, options) => new Promise((resolve, reject) => {
    calls.push({ url, body: JSON.parse(options.body), resolve, reject });
  }));
  const row = source({ enabled: false });
  feature.billingSources = { revision: 3, sources: [row] };
  const save = feature.toggleBillingSource(row, true);
  await feature.toggleBillingSource(row, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/billing-sources/example%2Fsource");
  assert.deepEqual(calls[0].body, { enabled: true, expectedRevision: 3 });
  calls[0].resolve({ revision: 4, enabled: true });
  await save;
  assert.deepEqual([row.enabled, feature.billingSources.revision, feature.billingSourceStarted], [true, 4, true]);
  const refused = feature.toggleBillingSource(row, false);
  calls[1].reject(new Error("Settings changed. Reload before saving."));
  await refused;
  assert.deepEqual([row.enabled, feature.billingSourceBusy], [true, ""]);
  assert.match(feature.billingSourcesError, /Reload/);
});

test("each month shows its size, and an unfinished month its last day", () => {
  const feature = setup();
  const months = (data) => JSON.parse(JSON.stringify(feature.billingSourceMonths(data).map(({ label, size }) => [label, size])));
  assert.deepEqual(months(null), []);
  assert.deepEqual(months({ coverage: [
    { start: "2026-02-01", end: "2026-02-28", bytes: 142600000 }, { start: "2026-12-01", end: "2026-12-15", bytes: 0 },
  ] }), [["February 2026", "142.6 MB"], ["December 2026, up to day 15", "0 B"]]);
});

test("role and warning say what the app can read and what to do", () => {
  const feature = setup();
  const describe = (access) => [feature.billingSourceRole(source({ access })), feature.billingSourceWarning(source({ access }))];
  const role = { name: "Billing account reader", scope: "/example", inherited: true };
  assert.deepEqual(describe({ status: "readable", roles: [role] }), ["Billing account reader (inherited)", ""]);
  assert.deepEqual(describe({ status: "readable", roles: [] }), ["Read access", ""]);
  assert.equal(describe({ status: "unverified", roles: [] })[0], "Unknown");
  assert.match(describe({ status: "unverified", roles: [] })[1], /permissions/);
  assert.equal(describe({ status: "denied", roles: [role] })[0], "Access denied");
  assert.match(describe({ status: "denied", roles: [] })[1], /Restore/);
  assert.match(feature.billingSourceRole(source({ access: { status: "readable", roles: [role] } }), true), /\/example/);
});

test("access issues already shown on a row are not repeated above the table", () => {
  const feature = setup();
  const row = source({ access: { status: "unverified" } });
  const covered = { code: "access_unverified", sourceId: row.sourceId };
  const unlisted = { code: "access_unverified", sourceId: "other" };
  const failed = { code: "profiles_unavailable", scope: "/example" };
  feature.billingSources = { sources: [row], discovery: { issues: [covered, unlisted, failed] } };
  assert.deepEqual([...feature.billingSourceIssues()], [unlisted, failed]);
  feature.billingSources = null;
  assert.equal(feature.billingSourceIssues().length, 0);
});

test("each kind of stored data is flushed from the panel limited to the source", () => {
  const feature = setup();
  const opened = [];
  feature.openFlush = (row, only) => { opened.push([row.id, only]); };
  assert.deepEqual([...feature.billingSourceActions(source()).map((action) => action.disabled)], [true, true]);
  const actions = feature.billingSourceActions(source({ data: { costDetails: { coverage: [], bytes: 1 }, priceSheet: { month: "2026-12" } } }));
  assert.deepEqual([...actions.map((action) => action.label)], ["Flush cost details…", "Flush price sheet…"]);
  for (const action of actions) action.action();
  assert.deepEqual(opened, [["cost_details", "example/source"], ["price_sheet", "example/source"]]);
});

test("a price sheet of an earlier month is flagged while its source is collected", () => {
  const feature = setup();
  const month = new Date().toISOString().slice(0, 7);
  const late = (value, enabled = true) => feature.billingSourceSheetLate(source({ enabled, data: { priceSheet: value && { month: value } } }));
  assert.deepEqual([late("2020-01"), late(month), late(null), late("2020-01", false)], [true, false, false, false]);
  assert.equal(feature.billingSourceMonth("2026-12"), "December 2026");
});
