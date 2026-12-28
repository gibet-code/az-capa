const ODCR_SIMULATION_MONTH_HOURS = 720;
const ODCR_SIMULATION_POLL_MS = 700;
const ODCR_SIMULATION_COVERED = Object.freeze({ good: 0.95, low: 0.8 });
const ODCR_SIMULATION_COVERED_HELP = "Covered is the share of past running hours that the reservations would cover: green from 95%, amber from 80%, red below. Red isn't always wrong: a VM stopped at night can be fine without a reservation.";
const ODCR_SIMULATION_HEADER_NAMES = 3;
const ODCR_SIMULATION_REGION_LINES = 50;
// Azure shares a reservation group with 100 consumers, besides the subscription that owns it.
const ODCR_SIMULATION_SHARED_SUBSCRIPTIONS = 101;
const ODCR_SIMULATION_SHARING = Object.freeze([
  { value: "all", label: "Across all subscriptions" },
  { value: "subscription", label: "Within each subscription" },
  { value: "none", label: "Not shared (one per resource)" },
]);
const ODCR_SIMULATION_EXCLUSIONS = Object.freeze({
  notFound: "not found, or you don't have access",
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

// Fixed, so that the scrolling table can't clip it. Placed above when there is no room below.
function odcrSimulationTooltipStyle(element) {
  const rect = element.getBoundingClientRect();
  const width = Math.min(340, window.innerWidth - 16), height = 170;
  return {
    left: `${Math.max(8, Math.min(rect.left - 12, window.innerWidth - width - 8))}px`,
    top: `${rect.bottom + height + 6 < window.innerHeight ? rect.bottom + 6 : Math.max(8, rect.top - height - 6)}px`,
  };
}

// What one reservation more or less changes, risk first. `good` is null when nothing visible changes.
function odcrSimulationImpact(line, quantity, delta) {
  if (delta < 0 && quantity === 0) return { title: "No reservation to remove.", items: [] };
  const usage = line.slotUsage[delta > 0 ? quantity : quantity - 1] ?? 0;
  const before = odcrSimulationQuantity(line, quantity), after = odcrSimulationQuantity(line, quantity + delta);
  const percent = (value) => (value === null ? "—" : odcrSimulationPercent(value));
  const item = (label, read, text, higherIsBetter, order = read) => {
    const [from, to] = [before, after].map((result) => text(read(result)));
    const [low, high] = [before, after].map(order);
    const up = from !== to && low !== null && high !== null && low !== high ? high > low : null;
    return { label, from, to, up, good: up === null ? null : up === higherIsBetter };
  };
  const cost = (result) => (result.costs === null || !line.rates.length ? null : result.unusedHours);
  return {
    title: `${delta > 0 ? "Add" : "Remove"} reservation ${delta > 0 ? quantity + 1 : quantity}, used ${odcrSimulationPercent(usage)} of the time`,
    items: [
      item("Covered", (result) => result.covered, percent, true),
      item("Uncovered hours a month", (result) => result.uncoveredHours, odcrSimulationHours, false),
      item("Usage", (result) => result.usage, percent, true),
      item("Unused hours a month", (result) => result.unusedHours, odcrSimulationHours, false),
      item("Extra cost a month", (result) => result.costs, odcrSimulationCostText, false, cost),
    ],
  };
}

function odcrSimulationImpactText(line, quantity, delta) {
  const { title, items } = odcrSimulationImpact(line, quantity, delta);
  return [title.replace(/\.$/, ""), ...items.map((item) => (item.from === item.to ? `${item.label} stays ${item.to}` : `${item.label} from ${item.from} to ${item.to}`))]
    .join(". ") + ".";
}

function odcrSimulationTotals(lines, quantities) {
  const totals = { quantity: 0, unusedHours: 0, uncoveredHours: 0, covered: null, lowLines: 0, costs: [], unpriced: 0 };
  const amounts = new Map();
  let running = 0;
  for (const line of lines) {
    const result = odcrSimulationQuantity(line, quantities[line.lineId]);
    totals.quantity += result.quantity;
    totals.unusedHours += result.unusedHours;
    totals.uncoveredHours += result.uncoveredHours;
    running += odcrSimulationRunning(line) * ODCR_SIMULATION_MONTH_HOURS;
    if (odcrSimulationCoveredLevel(result) === "low") totals.lowLines++;
    if (result.costs === null) totals.unpriced++;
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

function odcrSimulationNeededSubscriptions(line) {
  const ids = [...line.contributions.flatMap((item) => item.resourceIds || [item.resourceId]), ...line.tooLittleHistory];
  return new Set(ids.map((id) => id.split("/")[2])).size;
}

function odcrSimulationSharingWarning(line) {
  const count = odcrSimulationNeededSubscriptions(line);
  return count > ODCR_SIMULATION_SHARED_SUBSCRIPTIONS
    ? `Used by ${count} subscriptions, but Azure shares a reservation with at most ${ODCR_SIMULATION_SHARED_SUBSCRIPTIONS - 1} others. It must be split.` : "";
}

// Regions with the most running hours first; lines keep their order within a region.
function odcrSimulationRegions(lines, rows) {
  const names = new Map(rows.map((row) => [String(row.location || "").toLowerCase(), locationDisplay(row)]));
  const resources = new Map(rows.map((row) => [row.id, {
    name: coverageResourceName(row), icon: resourceTypeIcon(row.resourceType), type: coverageResourceTypeLabel(row),
  }]));
  const subscriptions = new Map(rows.map((row) => [String(row.subscriptionId).toLowerCase(), {
    name: row.subscriptionName || row.subscriptionId, icon: "icons/subscription.svg", type: "Subscription",
  }]));
  const regions = new Map();
  for (const line of lines) {
    const owner = line.resourceId || line.subscriptionId;
    line.owner = owner ? (line.resourceId ? resources : subscriptions).get(owner) || { name: owner, icon: GENERIC_RESOURCE_ICON, type: "Resource" } : null;
    if (!regions.has(line.location)) {
      regions.set(line.location, { location: line.location, name: names.get(line.location) || line.location, hours: 0, lines: [] });
    }
    const region = regions.get(line.location);
    region.hours += odcrSimulationRunning(line);
    region.lines.push(line);
  }
  // Frozen data isn't tracked by Alpine, which matters with thousands of lines.
  lines.forEach(Object.freeze);
  return [...regions.values()].map(Object.freeze).sort((left, right) => right.hours - left.hours || left.name.localeCompare(right.name));
}

// Resources to know about before reading the list: already reserved, then left out.
function odcrSimulationNotices(result, rows) {
  const names = new Map(rows.map((row) => [row.id, coverageResourceName(row)]));
  const notice = (key, text, ids) => Object.freeze({ key, text, resources: Object.freeze(ids.map((id) => Object.freeze({ id, name: names.get(id) || id }))) });
  const excluded = new Set(result.excluded.flatMap((item) => item.resourceIds));
  const backed = rows.filter((row) => row.protection?.backedInstanceCount > 0 && !excluded.has(row.id)).map((row) => row.id);
  return [
    ...(backed.length ? [notice("backed", `${backed.length.toLocaleString()} ${backed.length === 1 ? "resource already has" : "resources already have"} reserved capacity. Existing reservations are not deducted.`, backed)] : []),
    ...result.excluded.map((item) => notice(item.reason,
      `${item.resourceIds.length.toLocaleString()} excluded: ${ODCR_SIMULATION_EXCLUSIONS[item.reason] || item.reason}`, item.resourceIds)),
  ];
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
  const notes = [odcrSimulationSharingWarning(line)].filter(Boolean);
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
  const defect = () => { throw new Error("Capacity reservation plan response contract is invalid."); };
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
        || ![line.pricingMix, line.contributions, line.warnings, line.metricsIssues, line.tooLittleHistory].every(Array.isArray)) defect();
    ids.add(line.lineId);
  }
  return data;
}

// Small amounts stay visible: a nonzero value never reads as 0.
function odcrSimulationAmount(value) {
  return value > 0 && value < 0.05 ? `<${(0.1).toLocaleString()}` : value.toLocaleString(undefined, { maximumFractionDigits: 1 });
}

function odcrSimulationHoursText(value) {
  const amount = odcrSimulationAmount(value);
  return `${amount} ${amount === "1" ? "hour" : "hours"}`;
}

function odcrSimulationDayText(time) {
  return new Date(time).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" });
}

// Hours per day; null for a day without complete billing data.
function odcrSimulationDays(graph, quantity) {
  const size = 1440 / graph.intervalMinutes, hours = graph.intervalMinutes / 60;
  const start = Date.parse(`${graph.start}T00:00:00Z`);
  const days = [];
  for (let index = 0; index < graph.average.length; index += size) {
    const values = graph.average.slice(index, index + size).filter((value) => value !== null);
    const sum = (amount) => values.reduce((total, value) => total + amount(value) * hours, 0);
    days.push(values.length ? {
      time: start + days.length * 86400000,
      running: sum((value) => value), uncovered: sum((value) => Math.max(0, value - quantity)),
    } : null);
  }
  return days;
}

function odcrSimulationChartOption(graph, quantity) {
  const daily = graph.intervalMinutes >= 1440;
  const step = graph.intervalMinutes * 60000;
  const start = Date.parse(`${graph.start}T00:00:00Z`);
  const days = odcrSimulationDays(graph, quantity);
  const at = (value, index) => [start + (index + 0.5) * step, value];
  // Empty bars are left out, because the minimum height would make them visible.
  const bars = (name, color, amount) => ({
    type: "bar", name, stack: "count", silent: true, z: 3, barMinHeight: 3, barMinWidth: 2, barCategoryGap: daily ? "20%" : "0%",
    itemStyle: { color },
    data: graph.average.map((value, index) => at(value === null ? null : amount(value) || null, index)),
  });
  const line = { type: "line", showSymbol: false, silent: true };
  const series = [
    {
      ...line, name: "Running", z: 4, lineStyle: { opacity: 0 }, data: graph.average.map((value, index) => at(value ?? 0, index)),
      markLine: {
        silent: true, symbol: "none", lineStyle: { color: "#4c9aff", type: "solid", width: 2 },
        label: { color: "#e6edf3", backgroundColor: "#1a212b", padding: [2, 5], borderRadius: 3, position: "insideEndTop", formatter: `Reserved: ${quantity}` }, data: [{ yAxis: quantity }],
      },
    },
    bars("Covered", "#348c45", (value) => Math.min(value, quantity)),
    bars("Not covered", "#d29922", (value) => Math.max(0, value - quantity)),
  ];
  if (graph.peak) {
    series.push({
      ...line, name: "Short peaks", z: 2, itemStyle: { color: "#9aa7b4" }, lineStyle: { width: 1, type: "dotted", color: "#9aa7b4" },
      data: graph.peak.map(at),
    });
  }
  const highest = Math.max(quantity, ...graph.average.map((value) => value ?? 0), ...(graph.peak || []).map((value) => value ?? 0));
  return {
    useUTC: true, animation: false, grid: { left: 44, right: 16, top: 16, bottom: 28 },
    xAxis: {
      type: "time", min: start, max: start + graph.average.length * step,
      axisLabel: { color: "#9aa7b4", hideOverlap: true }, axisLine: { lineStyle: { color: "#2d3846" } },
    },
    yAxis: { type: "value", min: 0, max: Math.ceil(highest * 1.1) || 1, minInterval: 1, axisLabel: { color: "#9aa7b4" }, splitLine: { lineStyle: { color: "#2d3846" } } },
    tooltip: {
      trigger: "axis", confine: true, backgroundColor: "#222c38", borderColor: "#2d3846", textStyle: { color: "#e6edf3", fontSize: 12 },
      formatter(items) {
        const index = items[0]?.dataIndex;
        if (index === undefined) return "";
        const time = start + index * step, average = graph.average[index], peak = graph.peak?.[index] ?? null;
        const day = days[Math.floor(index * graph.intervalMinutes / 1440)];
        const title = `<strong>${odcrSimulationDayText(time)}</strong>`;
        if (!day || average === null) return `${title}<br>No complete billing data`;
        const whole = `${title}<br>${odcrSimulationHoursText(day.running)} running`
          + (day.running > 0 ? `<br>${day.uncovered > 0 ? `${odcrSimulationHoursText(day.uncovered)} not covered` : "All covered"}` : "");
        if (daily) return whole;
        const hour = new Date(time).toISOString().slice(11, 16);
        return `${whole}<br><br><strong>At ${hour} UTC</strong><br>${odcrSimulationAmount(average)} running on average`
          + (peak === null ? "" : `<br>${odcrSimulationAmount(peak)} at most`);
      },
    },
    series,
  };
}

function odcrSimulationChartSummary(graph, quantity) {
  const days = odcrSimulationDays(graph, quantity).filter(Boolean);
  if (!days.length) return "No complete billing data for this period.";
  const ran = days.filter((day) => day.running > 0);
  if (!ran.length) return "Nothing ran in this period.";
  const running = ran.reduce((total, day) => total + day.running, 0);
  // Hours a month are left to the list, which scales a recent resource to a full month.
  const peak = Math.max(0, ...(graph.peak || []).map((value) => value ?? 0));
  const uncovered = days.filter((day) => day.uncovered >= 0.05);
  const worst = uncovered.reduce((left, day) => (!left || day.uncovered > left.uncovered ? day : left), null);
  const on = uncovered.length === days.length ? "every day" : `on ${uncovered.length} of ${days.length} days`;
  return (ran.length === days.length ? `Ran every day, ${odcrSimulationAmount(running / days.length / 24)} on average`
    : `Ran on ${ran.length} of ${days.length} days`)
    + `${peak ? `, up to ${odcrSimulationAmount(peak)} at once` : ""}. `
    + (worst ? `With ${quantity} reserved, there are uncovered hours ${on}, up to ${odcrSimulationHoursText(worst.uncovered)} in a day (${odcrSimulationDayText(worst.time)}). `
      : `With ${quantity} reserved, all of it is covered. `)
    + ({
      metrics: "Based on Azure Monitor metrics.",
      billing: "Based on daily billing: the time of day and how many ran at once aren't known.",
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

    simulateOdcrResources(rows, trigger) {
      return this.openOdcrSimulation([...rows], trigger, this.vmMetadata?.odcrRequirements?.definitions || []);
    },

    openOdcrSimulationMenu(trigger) {
      const item = (label, rows) => ({
        label: `${label} (${rows.length.toLocaleString()})`,
        disabled: !rows.length,
        action: () => this.simulateOdcrResources(rows, trigger),
      });
      this.openCopyMenu([
        item("All filtered resources", this.filteredVms),
        item("Selected resources", this.vms.filter((vm) => this.isVmSelected(vm))),
      ], trigger, "left");
    },

    async openOdcrSimulation(rows, trigger = null, definitions = []) {
      if (!rows.length) return;
      this.closeCopyMenu(false);
      this.closeOdcrSimulation(false);
      const request = this._odcrSimulationRequests.begin();
      const current = () => this._odcrSimulationRequests.isCurrent(request.id);
      this._odcrSimulationReturnFocus = trigger;
      this.odcrSimulation = {
        key: request.id, rows, definitions, id: null, status: "running", label: "Checking access", complete: null, error: "",
        result: null, notices: [], regions: [], quantities: {}, expanded: null, graphs: {}, graphError: "",
        sharing: "all", pendingSharing: "", sharingError: "", shown: {},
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
          if (status.status !== "running") throw new Error(status.error?.message || "The plan failed.");
          this.odcrSimulation.label = status.progress.label;
          this.odcrSimulation.complete = status.progress.complete;
          await new Promise((resolve) => setTimeout(resolve, ODCR_SIMULATION_POLL_MS));
          if (!current()) return;
        }
        const result = prepareOdcrSimulation(await requestJson(`${url}/shopping-list?sharing=all`, { signal: request.signal }));
        if (!current()) return;
        this._applyOdcrSimulationList(result, "all");
        this.odcrSimulation.status = "ready";
      } catch (error) {
        if (error?.name === "AbortError" || !current()) return;
        this.odcrSimulation.status = "failed";
        this.odcrSimulation.error = error.message || String(error);
      }
    },

    _applyOdcrSimulationList(result, sharing) {
      const simulation = this.odcrSimulation;
      this._disposeOdcrSimulationChart();
      Object.assign(simulation, {
        sharing, pendingSharing: "", shown: {}, expanded: null, graphs: {}, graphError: "",
        quantities: Object.fromEntries(result.lines.map((line) => [line.lineId, line.recommended.quantity])),
        notices: odcrSimulationNotices(result, simulation.rows), regions: odcrSimulationRegions(result.lines, simulation.rows), result: Object.freeze(result),
      });
    },

    async changeOdcrSimulationSharing(select) {
      const simulation = this.odcrSimulation, sharing = select.value;
      if (this.odcrSimulationEdited && !confirm("Change how reservations are shared? Your changed quantities will be reset.")) {
        select.value = simulation.pendingSharing || simulation.sharing;
        return;
      }
      simulation.sharingError = "";
      simulation.pendingSharing = sharing === simulation.sharing ? "" : sharing;
      if (!simulation.pendingSharing) return;
      const current = () => this.odcrSimulation?.key === simulation.key && this.odcrSimulation.pendingSharing === sharing;
      try {
        const result = prepareOdcrSimulation(await requestJson(`/api/odcr/simulations/${simulation.id}/shopping-list?sharing=${sharing}`));
        if (current()) this._applyOdcrSimulationList(result, sharing);
      } catch (error) {
        if (!current()) return;
        simulation.pendingSharing = "";
        simulation.sharingError = `The list couldn't be changed: ${error.message || error}`;
      }
    },

    odcrSimulationShownLines(region) {
      return region.lines.slice(0, this.odcrSimulation?.shown[region.location] || ODCR_SIMULATION_REGION_LINES);
    },

    showMoreOdcrSimulationLines(region) {
      this.odcrSimulation.shown[region.location] = this.odcrSimulationShownLines(region).length + ODCR_SIMULATION_REGION_LINES;
    },

    get odcrSimulationSharingWarning() {
      const count = (this.odcrSimulation?.result?.lines || []).filter(odcrSimulationSharingWarning).length;
      return count ? `${count} ${count === 1 ? "line needs" : "lines need"} more than the 100 other subscriptions Azure can share a reservation with, and must be split. Expand a line to see its number.` : "";
    },

    _discardOdcrSimulation(id) {
      if (id) requestResponse(`/api/odcr/simulations/${id}`, { method: "DELETE", keepalive: true }).catch(() => {});
    },

    get odcrSimulationEdited() {
      const simulation = this.odcrSimulation;
      return !!simulation?.result?.lines.some((line) => simulation.quantities[line.lineId] !== line.recommended.quantity);
    },

    requestCloseOdcrSimulation() {
      if (this.odcrSimulationEdited && !confirm("Close this plan? Your changed quantities will be lost.")) return;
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
      return rows.length === 1 ? "Capacity reservation plan" : `Capacity reservation plan: ${rows.length.toLocaleString()} resources`;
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
          `/api/odcr/simulations/${id}/running-count?sharing=${simulation.sharing}&lineId=${encodeURIComponent(line.lineId)}`,
        );
        if (this.odcrSimulation?.id === id) this.odcrSimulation.graphs[line.lineId] = graph;
      } catch (error) {
        if (this.odcrSimulation?.id === id && this.odcrSimulation.expanded === line.lineId) {
          this.odcrSimulation.graphError = `The graph couldn't be loaded: ${error.message || error}`;
        }
      }
    },

    // The region and column headers stick below this block, whose height depends on its messages.
    pinOdcrSimulationTotals(element) {
      const body = element.closest(".odcr-simulation-body");
      new ResizeObserver(() => body.style.setProperty("--pinned", `${Math.floor(element.getBoundingClientRect().height)}px`)).observe(element);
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
      const controls = [...event.currentTarget.querySelectorAll('button:not([disabled]), a[href], select, summary, [tabindex="0"]')]
        .filter((element) => element.getClientRects().length);
      const first = controls[0], last = controls.at(-1);
      if (event.shiftKey && event.target === first || !event.shiftKey && event.target === last) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    },
  };
}
