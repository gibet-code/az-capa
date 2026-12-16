const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "..", "web", "js", "shared", "transport.js"), "utf8");

function harness(fetch, timers = { setTimeout, clearTimeout }, extras = {}) {
  let now = 0;
  const messages = [];
  const context = vm.createContext({
    fetch, Date: { now: () => now }, Error, AbortController, ...timers, messages,
    ...extras,
  });
  vm.runInContext(source, context);
  return {
    run: (code) => vm.runInContext(code, context),
    advance: (ms) => { now += ms; },
    messages,
  };
}

test("refresh is disabled locally and runs before the first authenticated request", async () => {
  const calls = [];
  const h = harness(async (url, options) => {
    calls.push([url, options]);
    return { ok: true, status: 200 };
  });
  await h.run('sendRequest("/api/me")');
  h.run("enableAuthRefresh()");
  await h.run('sendRequest("/api/features")');
  await h.run('sendRequest("/api/other")');
  assert.deepEqual(calls.map(([url]) => url), ["/api/me", "/.auth/refresh", "/api/features", "/api/other"]);
  assert.equal(calls[1][1].redirect, "error");
  h.advance(15 * 60 * 1000);
  await h.run('sendRequest("/api/other")');
  assert.deepEqual(calls.slice(-2).map(([url]) => url), ["/.auth/refresh", "/api/other"]);
});

test("concurrent requests share one refresh and wait for it", async () => {
  const calls = [];
  let finishRefresh;
  const h = harness((url) => {
    calls.push(url);
    if (url === "/.auth/refresh") return new Promise((resolve) => { finishRefresh = resolve; });
    return Promise.resolve({ ok: true });
  });
  h.run("enableAuthRefresh()");
  const requests = h.run('Promise.all([sendRequest("/api/one"), sendRequest("/api/two")])');
  assert.deepEqual(calls, ["/.auth/refresh"]);
  finishRefresh({ ok: true });
  await requests;
  assert.deepEqual(calls, ["/.auth/refresh", "/api/one", "/api/two"]);
});

test("failed refresh reports once, allows requests, and retries later", async () => {
  const calls = [];
  let succeed = false;
  const h = harness(async (url) => {
    calls.push(url);
    if (url === "/.auth/refresh") return { ok: succeed, status: succeed ? 200 : 403 };
    return { ok: true, status: 200 };
  });
  h.run("enableAuthRefresh(message => messages.push(message))");
  await h.run('sendRequest("/api/write", { method: "POST" })');
  await h.run('sendRequest("/api/other")');
  assert.deepEqual(calls, ["/.auth/refresh", "/api/write", "/api/other"]);
  assert.match(h.messages[0], /Could not renew your session.*HTTP 403/);
  h.advance(30000);
  await h.run('sendRequest("/api/other")');
  assert.equal(h.messages.length, 1);
  succeed = true;
  h.advance(30000);
  await h.run('sendRequest("/api/write", { method: "POST" })');
  assert.deepEqual(calls.slice(-2), ["/.auth/refresh", "/api/write"]);
  succeed = false;
  h.advance(15 * 60 * 1000);
  await h.run('sendRequest("/api/other")');
  assert.equal(h.messages.length, 2);
});

test("aborted requests are not sent after a shared refresh", async () => {
  const calls = [];
  let finishRefresh;
  const h = harness((url) => {
    calls.push(url);
    return new Promise((resolve) => { finishRefresh = resolve; });
  });
  h.run("enableAuthRefresh()");
  const controller = new AbortController();
  const send = h.run("sendRequest");
  const request = send("/api/write", { signal: controller.signal });
  controller.abort();
  finishRefresh({ ok: true });
  await assert.rejects(request, { name: "AbortError" });
  assert.deepEqual(calls, ["/.auth/refresh"]);
});

test("redirects and network errors are reported without blocking requests", async () => {
  for (const result of [{ ok: true, redirected: true, status: 200 }, new Error("offline")]) {
    const calls = [];
    const h = harness(async (url) => {
      calls.push(url);
      if (url !== "/.auth/refresh") return { ok: true, status: 200 };
      if (result instanceof Error) throw result;
      return result;
    });
    h.run("enableAuthRefresh(message => messages.push(message))");
    await h.run('sendRequest("/api/write", { method: "POST" })');
    assert.match(h.messages[0], /Could not renew your session/);
    assert.deepEqual(calls, ["/.auth/refresh", "/api/write"]);
  }
});

test("a stalled refresh times out and releases the API request", async () => {
  const calls = [];
  let expire;
  const h = harness((url, options) => {
    calls.push(url);
    if (url !== "/.auth/refresh") return Promise.resolve({ ok: true });
    return new Promise((_resolve, reject) => {
      options.signal.addEventListener("abort", () => reject(new Error("refresh timed out")));
    });
  }, {
    setTimeout: (callback, ms) => { assert.equal(ms, 10000); expire = callback; return 1; },
    clearTimeout: () => {},
  });
  h.run("enableAuthRefresh(message => messages.push(message))");
  const request = h.run('sendRequest("/api/other")');
  expire();
  await request;
  assert.deepEqual(calls, ["/.auth/refresh", "/api/other"]);
  assert.match(h.messages[0], /refresh timed out/);
});

test("an API authorization failure never replays a write", async () => {
  const calls = [];
  const h = harness(async (url) => {
    calls.push(url);
    return url === "/.auth/refresh" ? { ok: true } : { ok: false, status: 401 };
  });
  h.run("enableAuthRefresh()");
  const response = await h.run('sendRequest("/api/write", { method: "POST" })');
  assert.equal(response.status, 401);
  assert.deepEqual(calls, ["/.auth/refresh", "/api/write"]);
});

test("401 after refresh failure redirects once to Easy Auth login", async () => {
  const calls = [];
  const redirects = [];
  const h = harness(async (url) => {
    calls.push(url);
    if (url === "/.auth/refresh") return { ok: false, status: 403 };
    return { ok: false, status: 401 };
  }, { setTimeout, clearTimeout }, {
    window: {
      location: {
        pathname: "/",
        search: "",
        hash: "",
        assign: (url) => redirects.push(url),
      },
    },
  });
  h.run("enableAuthRefresh()");
  const first = await h.run('sendRequest("/api/odcr/coverage", { method: "POST" })');
  const second = await h.run('sendRequest("/api/odcr/coverage", { method: "POST" })');
  assert.equal(first.status, 401);
  assert.equal(second.status, 401);
  assert.deepEqual(calls, ["/.auth/refresh", "/api/odcr/coverage", "/api/odcr/coverage"]);
  assert.deepEqual(redirects, ["/.auth/login/aad?post_login_redirect_uri=%2F"]);
});
