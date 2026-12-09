class DemoRequestError extends Error {
  constructor(message, status = 400) {
    super(message);
    this.status = status;
  }
}

function createDemoTransport({ loadData, getStorage, referenceTime, storagePrefix }) {
  const decisionsKey = `${storagePrefix}.decisions`;
  const preferencesKey = `${storagePrefix}.preferences`;
  const canonical = (value) => String(value || "").trim().toLowerCase();
  const json = (body, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { "Content-Type": "application/json" },
  });
  let dataPromise = null;

  function prepareData(source) {
    const data = structuredClone(source);
    const day = 86400000;
    const shift = (Math.floor(Date.parse(referenceTime) / day) - Math.floor(Date.parse(data.referenceTime) / day)) * day;
    const shiftDate = (date) => new Date(Date.parse(date) + shift).toISOString();
    const usage = data.usage.metadata.usage;
    usage.dates = usage.dates.map((date) => shiftDate(date).slice(0, 10));
    usage.coverageStart = shiftDate(usage.coverageStart).slice(0, 10);
    usage.coverageEnd = shiftDate(usage.coverageEnd).slice(0, 10);
    for (const row of data.coverage.value) {
      if (row.odcrCoverage?.updatedAt) row.odcrCoverage.updatedAt = shiftDate(row.odcrCoverage.updatedAt);
    }
    return data;
  }

  async function getData(signal) {
    signal?.throwIfAborted();
    if (!dataPromise) {
      dataPromise = loadData().then(prepareData).catch((error) => {
        dataPromise = null;
        throw error;
      });
    }
    if (!signal) return dataPromise;
    let abort;
    const aborted = new Promise((_, reject) => {
      abort = () => reject(signal.reason);
      signal.addEventListener("abort", abort, { once: true });
    });
    try {
      return await Promise.race([dataPromise, aborted]);
    } finally {
      signal.removeEventListener("abort", abort);
    }
  }

  function parseBody(options) {
    let body;
    try {
      body = JSON.parse(options.body);
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      throw new DemoRequestError("Request body must be valid JSON.");
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      throw new DemoRequestError("Request body must be a JSON object.");
    }
    return body;
  }

  function matchesScope(body, data) {
    for (const key of ["subscriptionIds", "locations"]) {
      if (body[key] != null && (!Array.isArray(body[key]) || body[key].some((value) =>
        typeof value !== "string" || (key === "locations" && !value.trim())
      ))) throw new DemoRequestError(`${key} must be an array of strings.`);
    }
    const context = body.contextFilters ?? [];
    if (!Array.isArray(context)) throw new DemoRequestError("contextFilters must be an array.");
    const fields = data.coverage.metadata.businessContext.fields;
    const seen = new Set();
    for (const criterion of context) {
      if (!criterion || typeof criterion.fieldKey !== "string" || !criterion.fieldKey.trim()
        || seen.has(canonical(criterion.fieldKey)) || !Array.isArray(criterion.values)
        || !criterion.values.length || criterion.values.some((value) =>
          value !== null && (typeof value !== "string" || !value.trim())
        )) throw new DemoRequestError("Each Context filter requires a unique Field key and non-empty values.");
      seen.add(canonical(criterion.fieldKey));
    }
    const subscriptions = data.subscriptions.filter((subscription) =>
      (body.subscriptionIds == null || body.subscriptionIds.some((id) => canonical(id) === subscription.id))
      && context.every((criterion) => {
        const key = canonical(criterion.fieldKey);
        if (!Object.hasOwn(fields, key)) return false;
        const value = subscription.businessContext[key] ?? null;
        return criterion.values.some((selected) => selected === null ? value === null : canonical(selected) === canonical(value));
      })
    );
    const allowed = new Set(subscriptions.map((subscription) => subscription.id));
    return (row) => allowed.has(row.subscriptionId)
      && (body.locations == null || body.locations.some((location) => canonical(location) === row.location));
  }

  function parseChange(body, data) {
    if (!Array.isArray(body.resourceIds) || !body.resourceIds.length || body.resourceIds.length > 500) {
      throw new DemoRequestError("resourceIds must contain between 1 and 500 resource IDs.");
    }
    const known = new Set(data.coverage.value.map((row) => row.id));
    const ids = [...new Set(body.resourceIds.map((id) => {
      if (typeof id !== "string") throw new DemoRequestError("Each resourceIds item must be a resource ID string.");
      const normalized = canonical(id).replace(/\/+$/, "");
      if (!known.has(normalized)) throw new DemoRequestError("This resource is not part of the synthetic demo inventory.", 403);
      return normalized;
    }))];
    const decision = typeof body.decision === "string" ? body.decision.toLowerCase() : body.decision ?? null;
    const priority = typeof body.priority === "string" ? body.priority.toLowerCase() : body.priority ?? null;
    if (decision !== null && !["required", "not_required"].includes(decision)) {
      throw new DemoRequestError("decision must be required, not_required, or null.");
    }
    if ((decision === "required" && !["low", "medium", "high"].includes(priority))
      || (decision !== "required" && priority !== null)) {
      throw new DemoRequestError("A valid priority is required only when ODCR coverage is required.");
    }
    if (body.note != null && typeof body.note !== "string") throw new DemoRequestError("note must be a string or null.");
    const note = body.note?.trim() || null;
    if ((note && [...note].length > 500) || (decision === null && note !== null)) {
      throw new DemoRequestError("Notes must not exceed 500 characters and must be empty when clearing a decision.");
    }
    return { ids, decision, priority, note };
  }

  function readDecisions(data) {
    const serialized = getStorage().getItem(decisionsKey);
    if (serialized === null) return {};
    const stored = JSON.parse(serialized);
    if (!stored || typeof stored !== "object" || Array.isArray(stored)) {
      throw new Error("Stored demo decisions are invalid. Use Reset demo to restore the original data.");
    }
    for (const [id, value] of Object.entries(stored)) {
      if (!value || typeof value !== "object" || !Number.isFinite(Date.parse(value.updatedAt))) {
        throw new Error("Stored demo decisions are invalid. Use Reset demo to restore the original data.");
      }
      parseChange({ ...value, resourceIds: [id] }, data);
    }
    return stored;
  }

  function catalogue(data) {
    const fields = data.coverage.metadata.businessContext.fields;
    return {
      schemaVersion: 1,
      subscriptions: data.subscriptions.map((subscription) => ({
        value: subscription.id, label: subscription.name, secondaryLabel: subscription.id,
      })),
      locations: data.locations.map((location) => ({ value: location.id, label: location.name })),
      contextFields: Object.entries(fields).map(([fieldKey, name]) => {
        const values = new Map();
        for (const subscription of data.subscriptions) {
          const value = subscription.businessContext[fieldKey] ?? null;
          if (!values.has(value)) values.set(value, { value, label: value ?? "Not mapped", subscriptionCount: 0 });
          values.get(value).subscriptionCount += 1;
        }
        return { fieldKey, name, values: [...values.values()] };
      }),
      metadata: data.coverage.metadata,
    };
  }

  return {
    referenceTime,
    preferencesKey,
    reset() {
      const storage = getStorage();
      storage.removeItem(decisionsKey);
      storage.removeItem(preferencesKey);
    },
    async send(url, options = {}) {
      try {
        options.signal?.throwIfAborted();
        const route = `${(options.method || "GET").toUpperCase()} ${url}`;
        if (route === "GET /api/me") return json({
          name: "Demo visitor", detail: "Synthetic environment - no Azure connection",
          authenticated: false, local: false, roles: ["User"],
          capabilities: { useOdcr: true, administer: false },
        });
        if (route === "GET /api/features") return json({ features: [
          { id: "odcr", enabled: true }, { id: "allocation_events", enabled: false },
        ] });
        if (![
          "GET /api/global-filters/catalogue", "POST /api/odcr/coverage",
          "POST /api/odcr_usage/list", "PUT /api/odcr/coverage/decisions",
        ].includes(route)) throw new DemoRequestError(`Unsupported demo request: ${route}`, 404);
        const data = await getData(options.signal);
        options.signal?.throwIfAborted();
        if (route === "GET /api/global-filters/catalogue") return json(catalogue(data));
        const body = parseBody(options);
        if (route === "PUT /api/odcr/coverage/decisions") {
          const { ids, ...change } = parseChange(body, data);
          const stored = readDecisions(data);
          const coverage = {
            ...change, updatedAt: new Date().toISOString(),
            updatedBy: { tenantId: "demo", objectId: "demo-visitor", displayName: "Demo visitor (this browser)" },
          };
          for (const id of ids) stored[id] = coverage;
          getStorage().setItem(decisionsKey, JSON.stringify(stored));
          return json({ count: ids.length, value: ids.map((resourceId) => ({ resourceId, odcrCoverage: coverage })) });
        }
        const matches = matchesScope(body, data);
        if (route === "POST /api/odcr/coverage") {
          const stored = readDecisions(data);
          const value = data.coverage.value.filter(matches).map((row) => ({
            ...row, odcrCoverage: Object.hasOwn(stored, row.id) ? stored[row.id] : row.odcrCoverage,
          }));
          return json({ count: value.length, metadata: data.coverage.metadata,
            protectionDetails: data.coverage.protectionDetails, value });
        }
        const groups = data.usage.capacityReservationGroups.filter(matches);
        const reservations = data.usage.capacityReservations.filter(matches);
        return json({
          schemaVersion: data.usage.schemaVersion, count: reservations.length,
          counts: { capacityReservationGroups: groups.length, capacityReservations: reservations.length },
          metadata: data.usage.metadata, capacityReservationGroups: groups,
          capacityReservations: reservations, value: reservations,
        });
      } catch (error) {
        if (options.signal?.aborted || error.name === "AbortError") throw error;
        if (!(error instanceof DemoRequestError)) console.error("Demo request failed", error);
        return json({ message: error.message || "Demo request failed." }, error instanceof DemoRequestError ? error.status : 500);
      }
    },
  };
}

const demoRoot = new URL("../../", document.currentScript.src);
const demoTransport = createDemoTransport({
  referenceTime: new Date().toISOString(),
  storagePrefix: `az-capacity.demo.v1.${encodeURIComponent(demoRoot.pathname)}`,
  getStorage: () => window.localStorage,
  loadData: async () => {
    const response = await fetch(new URL("demo/fixtures.json", demoRoot));
    if (!response.ok) throw new Error(`Synthetic data could not be loaded (HTTP ${response.status}).`);
    return response.json();
  },
});

function sendRequest(url, options) {
  return demoTransport.send(url, options);
}
