const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "..", "web", "js", "features", "version.js"), "utf8");

function harness(version, fetch) {
  const warnings = [];
  const context = vm.createContext({ APP_VERSION: version, fetch, console: { warn: (...args) => warnings.push(args) } });
  vm.runInContext(source, context);
  return { feature: vm.runInContext("createVersionFeature()", context), context, warnings };
}

test("compares numeric stable versions without treating older, invalid or prerelease tags as updates", () => {
  const { context } = harness("v1.2.3", null);
  for (const [current, latest, expected] of [
    ["v1.2.3", "v1.10.0", true], ["v1.2.3", "v2.0.0", true],
    ["v1.2.3", "1.2.3", false], ["v1.2.3", "v1.2.2", false],
    ["v1.2.3", "v1.3.0-rc.1", false], ["development", "v2.0.0", false],
    ["v1.2.3", "v999999999999999999.0.0", false],
  ]) {
    assert.equal(context.isNewerVersion(current, latest), expected);
  }
});

test("shows a newer release with a fixed GitHub link and anonymous request", async () => {
  let request;
  const { feature } = harness("v1.2.3", async (...args) => {
    request = args;
    return { ok: true, json: async () => ({
      tag_name: "v1.10.0", draft: false, prerelease: false, html_url: "https://example.com/",
    }) };
  });
  await feature.checkForUpdates();
  assert.equal(feature.latestVersion, "v1.10.0");
  assert.equal(feature.releaseUrl, "https://github.com/gibet-code/az-capa/releases/tag/v1.10.0");
  assert.equal(request[1].credentials, "omit");
  assert.equal(request[1].referrerPolicy, "no-referrer");
});

test("does not announce releases for errors, unknown builds or the demo", async () => {
  for (const response of [
    { ok: false, status: 403 },
    { ok: true, json: async () => ({ tag_name: "v2.0.0", draft: false, prerelease: true }) },
  ]) {
    const { feature, warnings } = harness("v1.0.0", async () => response);
    await feature.checkForUpdates();
    assert.equal(feature.latestVersion, "");
    assert.match(feature.versionCheckMessage, /unavailable/);
    assert.equal(warnings.length, 1);
  }
  for (const [version, demo] of [["development", false], ["v1.0.0", true]]) {
    const { feature } = harness(version, () => { throw new Error("unexpected request"); });
    feature.demo = demo;
    await feature.checkForUpdates();
    assert.equal(feature.latestVersion, "");
  }
});

test("a current release does not display a banner", async () => {
  const { feature } = harness("v1.2.3", async () => ({
    ok: true, json: async () => ({ tag_name: "v1.2.3", draft: false, prerelease: false }),
  }));
  await feature.checkForUpdates();
  assert.equal(feature.latestVersion, "");
  assert.match(feature.versionCheckMessage, /No newer/);
});
