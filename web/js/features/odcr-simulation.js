const ODCR_SIMULATION_MAX_RESOURCES = 500;
const ODCR_SIMULATION_MONTH_HOURS = 720;
const ODCR_SIMULATION_POLL_MS = 700;
const ODCR_SIMULATION_COVERED = Object.freeze({ good: 0.95, low: 0.8 });
const ODCR_SIMULATION_HEADER_NAMES = 3;
const ODCR_SIMULATION_EXCLUSIONS = Object.freeze({
  dedicatedHost: "runs on a dedicated host, which Azure bills instead of the VM",
  sizeNotSupported: "size doesn't support capacity reservations",
  sizeUnknown: "size is unknown",
  spot: "Spot, which can't use capacity reservations",
});
const ODCR_SIMULATION_METRIC_ISSUES = Object.freeze({
  billingMismatch: "Azure Monitor metrics don't match the billed hours",
  accessDenied: "the application isn't allowed to read Azure Monitor metrics",
  unavailable: "Azure Monitor metrics couldn't be read",
  noData: "Azure Monitor has no metrics for this period",
});

function odcrSimulationPercent(value) {
  return `${(value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
}

function odcrSimulationHours(value) {
  return Math.round(value).toLocaleString();
}

function odcrSimulationHourWord(value) {
  return Math.round(value) === 1 ? "hour" : "hours";
}

function odcrSimulationCostText(costs) {
  if (costs === null) return "Not available";
  if (!costs.length) return "—";
  return costs.map((cost) => cost.amount !== 0 && Math.abs(cost.amount) < 0.01
    ? `${cost.currency} ${cost.amount < 0 ? "-" : ""}<0.01`
    : formatCurrencyAmount(cost.amount, cost.currency, "code")).join(" + ");
}

// An unused hour costs every listed amount together; currencies are never merged.
function odcrSimulationCost(line, unusedHours) {
  if (unusedHours <= 0) return line.rates.map((rate) => ({ currency: rate.currency, amount: 0 }));
  if (!line.rates.length) return null;
  return line.rates.map((rate) => ({ currency: rate.currency, amount: rate.hourly * unusedHours }));
}

function odcrSimulationRunning(line) {
  return line.slotUsage.reduce((total, usage) => total + usage, 0);
}

function odcrSimulationQuantity(line, quantity) {
  const running = odcrSimulationRunning(line);
  const used = odcrSimulationRunning({ slotUsage: line.slotUsage.slice(0, quantity) });
  const unusedHours = (quantity - used) * ODCR_SIMULATION_MONTH_HOURS;
  return {
    quantity,
    usage: quantity ? used / quantity : null,
    unusedHours,
    uncoveredHours: (running - used) * ODCR_SIMULATION_MONTH_HOURS,
    // Null, never 100%, when there is no usage to cover.
    covered: running > 0 ? used / running : null,
    costs: odcrSimulationCost(line, unusedHours),
  };
}

// Judged as displayed, so that "95%" is never shown in the color of a lower value.
// A line that shows no uncovered hour has nothing to look at, whatever its share.
function odcrSimulationCoveredLevel({ covered, uncoveredHours }) {
  if (covered === null) return "";
  const shown = Math.round(covered * 1000) / 1000;
  if (shown >= ODCR_SIMULATION_COVERED.good) return "good";
  if (Math.round(uncoveredHours) === 0) return "";
  return shown >= ODCR_SIMULATION_COVERED.low ? "warn" : "low";
}

function odcrSimulationCoveredText(covered) {
  return covered === null ? "—" : odcrSimulationPercent(covered);
}

function odcrSimulationStepText(line, quantity, delta) {
  if (delta < 0 && quantity === 0) return "No reservation to remove.";
  const usage = line.slotUsage[delta > 0 ? quantity : quantity - 1] ?? 0;
  const usedHours = usage * ODCR_SIMULATION_MONTH_HOURS, unused = ODCR_SIMULATION_MONTH_HOURS - usedHours;
  const cost = odcrSimulationCostText(odcrSimulationCost(line, unused));
  const priced = line.rates.length > 0;
  const [before, after] = [quantity, quantity + delta]
    .map((value) => odcrSimulationCoveredText(odcrSimulationQuantity(line, value).covered));
  const effect = before === "—" ? "" : before === after ? ` Covered stays at ${after}.` : ` Covered goes from ${before} to ${after}.`;
  if (delta > 0) {
    return `Reservation ${quantity + 1}: used ${odcrSimulationPercent(usage)} of the time, ${odcrSimulationHours(unused)} unused ${odcrSimulationHourWord(unused)}, `
      + (priced ? `+${cost} a month.` : "cost not available.") + effect;
  }
  return `Without reservation ${quantity}: ${priced ? `saves ${cost} a month` : "saving not available"}, `
    + `leaves ${odcrSimulationHours(usedHours)} used ${odcrSimulationHourWord(usedHours)} a month uncovered.${effect}`;
}

function odcrSimulationTotals(lines, quantities) {
  const totals = { quantity: 0, unusedHours: 0, uncoveredHours: 0, covered: null, lowLines: 0, costs: [], incomplete: false };
  const amounts = new Map();
  let running = 0;
  for (const line of lines) {
    const result = odcrSimulationQuantity(line, quantities[line.lineId]);
    totals.quantity += result.quantity;
    totals.unusedHours += result.unusedHours;
    totals.uncoveredHours += result.uncoveredHours;
    running += odcrSimulationRunning(line) * ODCR_SIMULATION_MONTH_HOURS;
    if (odcrSimulationCoveredLevel(result) === "low") totals.lowLines++;
    if (result.costs === null) totals.incomplete = true;
    for (const cost of result.costs || []) amounts.set(cost.currency, (amounts.get(cost.currency) || 0) + cost.amount);
  }
  if (running > 0) totals.covered = 1 - totals.uncoveredHours / running;
  totals.costs = [...amounts].sort(([left], [right]) => left.localeCompare(right))
    .map(([currency, amount]) => ({ currency, amount }));
  return totals;
}

function odcrSimulationDeployment(line) {
  if (line.physicalZone === null) return "Regional";
  return line.physicalZone === "unknown" ? "Unresolved" : `Phy Zone ${line.physicalZone}`;
}

// Regions with the most running hours first; lines keep their order within a region.
function odcrSimulationRegions(lines, rows) {
  const names = new Map(rows.map((row) => [String(row.location || "").toLowerCase(), locationDisplay(row)]));
  const regions = new Map();
  for (const line of lines) {
    if (!regions.has(line.location)) {
      regions.set(line.location, { location: line.location, name: names.get(line.location) || line.location, hours: 0, lines: [] });
    }
    const region = regions.get(line.location);
    region.hours += odcrSimulationRunning(line);
    region.lines.push(line);
  }
  return [...regions.values()].sort((left, right) => right.hours - left.hours || left.name.localeCompare(right.name));
}

function odcrSimulationNames(names) {
  const others = names.length - ODCR_SIMULATION_HEADER_NAMES;
  return names.slice(0, ODCR_SIMULATION_HEADER_NAMES).join(", ")
    + (others > 0 ? ` and ${others} ${others === 1 ? "other" : "others"}` : "");
}

// Subscriptions with the most selected resources first: usage isn't known per subscription.
function odcrSimulationSubscriptions(rows) {
  const subscriptions = new Map();
  for (const row of rows) {
    const entry = subscriptions.get(row.subscriptionId) || { name: row.subscriptionName || row.subscriptionId, count: 0 };
    entry.count++;
    subscriptions.set(row.subscriptionId, entry);
  }
  return [...subscriptions.values()]
    .sort((left, right) => right.count - left.count || left.name.localeCompare(right.name)).map((entry) => entry.name);
}

function odcrSimulationLineNotes(line) {
  const notes = [];
  const { low, high } = line.recommended;
  if (line.recommended.source === "estimate") {
    const reasons = [...new Set(line.metricsIssues.map((issue) => ODCR_SIMULATION_METRIC_ISSUES[issue.reason] || issue.reason))];
    notes.push(`The recommendation is between ${low} and ${high}: daily billing doesn't show when instances overlapped`
      + `${reasons.length ? `, and ${reasons.join("; ")}` : ""}.`);
  } else if (line.usageEstimated) {
    notes.push("The recommendation is certain, but the usage of extra reservations is an estimate.");
  }
  if (line.zoneSplitEstimated) notes.push("The split between zones is an estimate: the zone of past instances isn't known.");
  if (line.tooLittleHistory.length) {
    notes.push(`${line.tooLittleHistory.length} ${line.tooLittleHistory.length === 1 ? "resource has" : "resources have"} less than 14 days of history and ${line.tooLittleHistory.length === 1 ? "isn't" : "aren't"} counted.`);
  }
  return notes;
}

function odcrSimulationWarningText(warning, definitions = []) {
  if (warning.code === "billedHours") return "Some billing records had no usable hours, so real usage can be higher.";
  const label = definitions.find((definition) => definition.key === warning.code)?.label || warning.code;
  return `Prerequisite ${warning.status === "Failed" ? "not met" : "not verified"}: ${label}.`;
}

function prepareOdcrSimulation(data) {
  const defect = () => { throw new Error("ODCR simulation response contract is invalid."); };
  const count = (value) => Number.isInteger(value) && value >= 0;
  const finite = (value) => typeof value === "number" && Number.isFinite(value);
  if (!data?.window || typeof data.window.start !== "string" || typeof data.window.end !== "string" || !Array.isArray(data.lines)
      || !Array.isArray(data.excluded) || !Array.isArray(data.tooLittleHistory)
      || data.existingReservationsDeducted !== false) defect();
  const ids = new Set();
  for (const line of data.lines) {
    const recommended = line.recommended;
    if (typeof line.lineId !== "string" || ids.has(line.lineId) || !recommended || !count(recommended.quantity)
        || !count(recommended.low) || !count(recommended.high)
        || !["billing", "metrics", "estimate"].includes(recommended.source)
        || !Array.isArray(line.slotUsage) || !line.slotUsage.every((usage) => finite(usage) && usage >= 0 && usage <= 1)
        || !Array.isArray(line.rates) || !line.rates.every((rate) => typeof rate.currency === "string" && finite(rate.hourly))
        || ![line.pricingMix, line.warnings, line.metricsIssues, line.tooLittleHistory].every(Array.isArray)) defect();
    ids.add(line.lineId);
  }
  return data;
}

function odcrSimulationGraphPoints(graph) {
  const start = Date.parse(`${graph.start}T00:00:00Z`);
  return graph.average.map((value, index) => [start + index * graph.intervalMinutes * 60000, value, graph.peak?.[index] ?? null]);
}

function odcrSimulationChartOption(graph, quantity) {
  const points = odcrSimulationGraphPoints(graph);
  const base = { type: "line", step: graph.intervalMinutes >= 1440 ? "end" : false, showSymbol: false, silent: true };
  const area = (name, color, value) => ({
    ...base, name, lineStyle: { width: 0 }, itemStyle: { color }, areaStyle: { color, opacity: 0.55 }, stack: "count",
    data: points.map(([time, average]) => [time, average === null ? null : value(average)]),
  });
  const lines = [
    area("Covered", "#3fb950", (average) => Math.min(average, quantity)),
    area("Not covered", "#d29922", (average) => Math.max(0, average - quantity)),
  ];
  if (graph.peak) {
    lines.push({
      ...base, name: "Short peaks", itemStyle: { color: "#9aa7b4" }, lineStyle: { width: 1, type: "dotted", color: "#9aa7b4" },
      data: points.map(([time, , peak]) => [time, peak]),
    });
  }
  lines[0].markLine = {
    silent: true, symbol: "none", lineStyle: { color: "#4c9aff", type: "solid", width: 2 },
    label: { color: "#e6edf3", position: "insideEndTop", formatter: `Reserved: ${quantity}` }, data: [{ yAxis: quantity }],
  };
  const highest = Math.max(quantity, ...points.flatMap(([, average, peak]) => [average ?? 0, peak ?? 0]));
  return {
    useUTC: true, animation: false, grid: { left: 44, right: 16, top: 16, bottom: 28 },
    xAxis: { type: "time", axisLabel: { color: "#9aa7b4", hideOverlap: true }, axisLine: { lineStyle: { color: "#2d3846" } } },
    yAxis: { type: "value", min: 0, max: Math.ceil(highest * 1.1) || 1, minInterval: 1, axisLabel: { color: "#9aa7b4" }, splitLine: { lineStyle: { color: "#2d3846" } } },
    tooltip: {
      trigger: "axis", confine: true, backgroundColor: "#222c38", borderColor: "#2d3846", textStyle: { color: "#e6edf3", fontSize: 12 },
      formatter(items) {
        const point = points[items[0]?.dataIndex];
        if (!point) return "";
        const time = new Date(point[0]).toISOString().slice(0, graph.intervalMinutes >= 1440 ? 10 : 16).replace("T", " ");
        const number = (value) => value.toLocaleString(undefined, { maximumFractionDigits: 1 });
        return `${time} UTC<br>${point[1] === null ? "No complete billing data" : `Running on average: ${number(point[1])}`}`
          + `${point[2] === null ? "" : `<br>Highest: ${number(point[2])}`}`;
      },
    },
    series: lines,
  };
}

function odcrSimulationChartSummary(graph, quantity) {
  const values = graph.average.filter((value) => value !== null);
  if (!values.length) return "No complete billing data for this period.";
  const number = (value) => value.toLocaleString(undefined, { maximumFractionDigits: 1 });
  const total = values.reduce((sum, value) => sum + value, 0);
  const uncovered = values.reduce((sum, value) => sum + Math.max(0, value - quantity), 0);
  const peaks = (graph.peak || []).filter((value) => value !== null);
  const lowest = number(Math.min(...values)), highest = number(Math.max(...values));
  const range = lowest === highest
    ? `${lowest} ${lowest === "1" ? "instance" : "instances"} running throughout`
    : `${lowest} to ${highest} instances running, ${number(total / values.length)} on average`;
  return range
    + `${peaks.length ? `, with a highest peak of ${number(Math.max(...peaks))}` : ""}. `
    + `${total ? odcrSimulationPercent(uncovered / total) : "0%"} of the usage is above ${quantity} reserved. `
    + ({
      metrics: "Based on Azure Monitor metrics, shown as hourly averages.",
      billing: "Based on daily billing, shown as daily averages: when instances ran during a day isn't visible.",
      mixed: "Part-time instances without metrics are spread evenly over each day.",
    }[graph.source] || "");
}

function createOdcrSimulationFeature() {
  return {
    odcrSimulation: null,
    _odcrSimulationRequests: createLatestRequest(),
    _odcrSimulationReturnFocus: null,
    _odcrSimulationChart: null,
    _odcrSimulationChartElement: null,

    async openOdcrSimulation(rows, trigger = null, definitions = []) {
      if (!rows.length || rows.length > ODCR_SIMULATION_MAX_RESOURCES) return;
      this.closeCopyMenu(false);
      this.closeOdcrSimulation(false);
      const request = this._odcrSimulationRequests.begin();
      const current = () => this._odcrSimulationRequests.isCurrent(request.id);
      this._odcrSimulationReturnFocus = trigger;
      this.odcrSimulation = {
        key: request.id, rows, definitions, id: null, status: "running", label: "Checking access", complete: null, error: "",
        result: null, regions: [], quantities: {}, expanded: null, graphs: {}, graphError: "",
      };
      try {
        // Not aborted on close: the answer holds the ID needed to discard it.
        const started = await requestJson("/api/odcr/simulations", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ resourceIds: rows.map((row) => row.id) }),
        });
        if (!current()) {
          this._discardOdcrSimulation(started.simulationId);
          return;
        }
        this.odcrSimulation.id = started.simulationId;
        const url = `/api/odcr/simulations/${started.simulationId}`;
        for (;;) {
          const status = await requestJson(url, { signal: request.signal });
          if (!current()) return;
          if (status.status === "ready") break;
          if (status.status !== "running") throw new Error(status.error?.message || "The simulation failed.");
          this.odcrSimulation.label = status.progress.label;
          this.odcrSimulation.complete = status.progress.complete;
          await new Promise((resolve) => setTimeout(resolve, ODCR_SIMULATION_POLL_MS));
          if (!current()) return;
        }
        const result = prepareOdcrSimulation(await requestJson(`${url}/shopping-list?sharing=all`, { signal: request.signal }));
        if (!current()) return;
        this.odcrSimulation.quantities = Object.fromEntries(result.lines.map((line) => [line.lineId, line.recommended.quantity]));
        this.odcrSimulation.regions = odcrSimulationRegions(result.lines, rows);
        this.odcrSimulation.result = result;
        this.odcrSimulation.status = "ready";
      } catch (error) {
        if (error?.name === "AbortError" || !current()) return;
        this.odcrSimulation.status = "failed";
        this.odcrSimulation.error = error.message || String(error);
      }
    },

    _discardOdcrSimulation(id) {
      if (id) requestResponse(`/api/odcr/simulations/${id}`, { method: "DELETE", keepalive: true }).catch(() => {});
    },

    get odcrSimulationEdited() {
      const simulation = this.odcrSimulation;
      return !!simulation?.result?.lines.some((line) => simulation.quantities[line.lineId] !== line.recommended.quantity);
    },

    requestCloseOdcrSimulation() {
      if (this.odcrSimulationEdited && !confirm("Close this simulation? Your changed quantities will be lost.")) return;
      this.closeOdcrSimulation();
    },

    closeOdcrSimulation(restoreFocus = true) {
      if (!this.odcrSimulation) return;
      this.closeCopyMenu(false);
      this._odcrSimulationRequests.cancel();
      this._discardOdcrSimulation(this.odcrSimulation.id);
      this._disposeOdcrSimulationChart();
      const trigger = this._odcrSimulationReturnFocus;
      this.odcrSimulation = null;
      this._odcrSimulationReturnFocus = null;
      if (restoreFocus) this.$nextTick(() => { if (!this.odcrSimulation && trigger?.isConnected) trigger.focus(); });
    },

    get odcrSimulationTitle() {
      const rows = this.odcrSimulation?.rows || [];
      return rows.length === 1 ? "Capacity reservation simulation" : `Capacity reservation simulation: ${rows.length} resources`;
    },

    get odcrSimulationHeader() {
      const { regions = [], rows = [] } = this.odcrSimulation || {};
      const field = (label, names) => ({ label, text: odcrSimulationNames(names), title: names.join(", ") });
      const known = [...new Set(rows.map(locationDisplay))];
      // Several regions are only ordered once the result is known.
      const region = regions.length || known.length === 1
        ? field("Region", regions.length ? regions.map((item) => item.name) : known)
        : { label: "Region", text: `${known.length} regions`, title: known.join(", ") };
      const shared = [field("Subscription", odcrSimulationSubscriptions(rows)), region];
      return rows.length === 1
        ? [field("Resource group", [rows[0].resourceGroup]), ...shared, field("Size", [rows[0].vmSize || "—"])] : shared;
    },

    get odcrSimulationTotal() {
      const simulation = this.odcrSimulation;
      return odcrSimulationTotals(simulation?.result?.lines || [], simulation?.quantities || {});
    },

    get odcrSimulationExclusions() {
      return (this.odcrSimulation?.result?.excluded || []).map((item) => ({
        reason: item.reason, resourceIds: item.resourceIds,
        text: `${item.resourceIds.length} excluded: ${ODCR_SIMULATION_EXCLUSIONS[item.reason] || item.reason}`,
      }));
    },

    odcrSimulationResourceName(id) {
      const row = this.odcrSimulation?.rows.find((item) => item.id === id);
      return row ? coverageResourceName(row) : id;
    },

    changeOdcrSimulationQuantity(line, delta) {
      this.setOdcrSimulationQuantity(line, this.odcrSimulation.quantities[line.lineId] + delta);
    },

    setOdcrSimulationQuantity(line, quantity) {
      if (quantity < 0) return;
      this.odcrSimulation.quantities[line.lineId] = quantity;
      if (this.odcrSimulation.expanded === line.lineId) this.renderOdcrSimulationChart();
    },

    async toggleOdcrSimulationLine(line) {
      const simulation = this.odcrSimulation;
      this._disposeOdcrSimulationChart();
      simulation.graphError = "";
      simulation.expanded = simulation.expanded === line.lineId ? null : line.lineId;
      if (!simulation.expanded || simulation.graphs[line.lineId]) return;
      const id = simulation.id;
      try {
        const graph = await requestJson(
          `/api/odcr/simulations/${id}/running-count?sharing=all&lineId=${encodeURIComponent(line.lineId)}`,
        );
        if (this.odcrSimulation?.id === id) this.odcrSimulation.graphs[line.lineId] = graph;
      } catch (error) {
        if (this.odcrSimulation?.id === id && this.odcrSimulation.expanded === line.lineId) {
          this.odcrSimulation.graphError = `The graph couldn't be loaded: ${error.message || error}`;
        }
      }
    },

    mountOdcrSimulationChart(element) {
      this._disposeOdcrSimulationChart();
      this._odcrSimulationChartElement = element;
      this._odcrSimulationChart = createEchartsAdapter();
      this.$nextTick(() => this.renderOdcrSimulationChart());
    },

    renderOdcrSimulationChart() {
      const simulation = this.odcrSimulation;
      const graph = simulation?.graphs[simulation.expanded];
      if (!graph || !this._odcrSimulationChartElement?.isConnected) return;
      this._odcrSimulationChart.render(
        this._odcrSimulationChartElement, odcrSimulationChartOption(graph, simulation.quantities[simulation.expanded]),
      );
    },

    _disposeOdcrSimulationChart() {
      this._odcrSimulationChart?.dispose();
      this._odcrSimulationChart = null;
      this._odcrSimulationChartElement = null;
    },

    odcrSimulationKeydown(event) {
      if (this.copyMenuKeydown(event)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        this.requestCloseOdcrSimulation();
      }
      if (event.key !== "Tab") return;
      const controls = [...event.currentTarget.querySelectorAll('button:not([disabled]), a[href], summary, [tabindex="0"]')]
        .filter((element) => element.getClientRects().length);
      const first = controls[0], last = controls.at(-1);
      if (event.shiftKey && event.target === first || !event.shiftKey && event.target === last) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    },
  };
}
