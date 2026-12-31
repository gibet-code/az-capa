const ODCR_PLAN_MONTH_HOURS = 720;
const ODCR_PLAN_POLL_MS = 700;
const ODCR_PLAN_COVERED = Object.freeze({ good: 0.95, low: 0.8 });
const ODCR_PLAN_COVERED_HELP = "Covered is the share of past running hours that the reservations would cover: green from 95%, amber from 80%, red below. Red isn't always wrong: a VM stopped at night can be fine without a reservation.";
const ODCR_PLAN_HEADER_NAMES = 3;
const ODCR_PLAN_REGION_LINES = 50;
// Azure shares a reservation group with 100 consumers, besides the subscription that owns it.
const ODCR_PLAN_SHARED_SUBSCRIPTIONS = 101;
const ODCR_PLAN_SHARING = Object.freeze([
  { value: "all", label: "Across all subscriptions" },
  { value: "subscription", label: "Within each subscription" },
  { value: "none", label: "Not shared (one per resource)" },
]);
const ODCR_PLAN_EXCLUSIONS = Object.freeze({
  notFound: "not found, or you don't have access",
  dedicatedHost: "runs on a dedicated host, which Azure bills instead of the VM",
  sizeNotSupported: "size doesn't support capacity reservations",
  sizeUnknown: "size is unknown",
  spot: "Spot, which can't use capacity reservations",
});
const ODCR_PLAN_METRIC_ISSUES = Object.freeze({
  billingMismatch: "Azure Monitor metrics don't match the billed hours",
  accessDenied: "the application isn't allowed to read Azure Monitor metrics",
  unavailable: "Azure Monitor metrics couldn't be read",
  noData: "Azure Monitor has no metrics for this period",
});

const ODCR_PLAN_PRICING = Object.freeze([
  { value: "historical", label: "Historical mix" },
  { value: "payg", label: "PAYG" },
  { value: "ri1y", label: "RI 1y" },
  { value: "ri3y", label: "RI 3y" },
  { value: "sp1y", label: "SP 1y" },
  { value: "sp3y", label: "SP 3y" },
]);
const ODCR_PLAN_DEFAULT_PRICE = Object.freeze({ model: "historical", fallback: true });
const ODCR_PLAN_NO_PRICE = Object.freeze({
  noHours: "the current size has no billed hours in the period",
  negativeHours: "the bill cancels more hours than it has in the period",
  noCost: "the billed hours of the period have no cost",
  noPriceSheet: "the price sheet of this billing source isn't collected yet",
  noPriceList: "the Azure price list of this region isn't collected yet",
  noMeter: "this size wasn't found in the Azure price list",
  noPrice: "the price sheet has no price for this size",
  notSold: "Azure no longer sells this reservation or savings plan",
  noExchangeRate: "the bill has no exchange rate for the currency of the price sheet",
  sourcesDiffer: "the billing sources of these resources have different prices",
});

function odcrPlanPercent(value) {
  return `${(value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
}

function odcrPlanHours(value) {
  return Math.round(value).toLocaleString();
}

function odcrPlanCostText(costs) {
  if (costs === null) return "Not available";
  if (!costs.length) return "—";
  return costs.map((cost) => cost.amount !== 0 && Math.abs(cost.amount) < 0.01
    ? `${cost.amount < 0 ? "-" : ""}${cost.currency} <0.01`
    : formatCurrencyAmount(cost.amount, cost.currency, "code")).join(" + ");
}

function odcrPlanPricingLabel(model) {
  return ODCR_PLAN_PRICING.find((option) => option.value === model)?.label || model;
}

// The chosen option of a line, or the savings plan replacing a reservation that isn't available.
function odcrPlanPrice(line, { model, fallback }) {
  const option = line.pricing[model];
  return option.unavailable && fallback && option.fallback ? option.fallback : option;
}

// An hour costs every listed amount together; currencies are never merged.
function odcrPlanAmounts(prices, hours) {
  return prices.map(({ currency, hourly }) => ({ currency, amount: hourly * hours || 0 }));
}

function odcrPlanSum(...lists) {
  const amounts = new Map();
  for (const { currency, amount } of lists.flat()) amounts.set(currency, (amounts.get(currency) || 0) + amount);
  return [...amounts].sort(([left], [right]) => left.localeCompare(right)).map(([currency, amount]) => ({ currency, amount }));
}

// Impact on the bill, in two parts: running hours move to the chosen price, unused hours are added.
function odcrPlanCost(line, quantity, usedHours, unusedHours, choice) {
  const price = odcrPlanPrice(line, choice);
  if (price.unavailable) return quantity ? null : { change: [], unused: [], costs: [] };
  const change = odcrPlanAmounts(price.coveredChange, usedHours), unused = odcrPlanAmounts(price.unused, unusedHours);
  return { change, unused, costs: odcrPlanSum(change, unused) };
}

function odcrPlanNoPriceText(line, choice = ODCR_PLAN_DEFAULT_PRICE) {
  const code = odcrPlanPrice(line, choice).unavailable;
  return code ? `No price: ${ODCR_PLAN_NO_PRICE[code] || code}.` : "";
}

function odcrPlanFallback(line, choice) {
  const { unavailable, fallback } = line.pricing[choice.model];
  return unavailable && choice.fallback && fallback ? {
    label: odcrPlanPricingLabel(fallback.model),
    text: `${odcrPlanPricingLabel(choice.model)} is not available: ${ODCR_PLAN_NO_PRICE[unavailable] || unavailable}. ${odcrPlanPricingLabel(fallback.model)} is used instead.`,
  } : null;
}

// What the impact of a line is made of, for its hint.
function odcrPlanCostDetails(line, quantity, choice) {
  const result = odcrPlanQuantity(line, quantity, choice);
  if (!result.costs) return { note: odcrPlanNoPriceText(line, choice), items: [] };
  return {
    note: odcrPlanFallback(line, choice)?.text || "",
    items: [
      { label: `Pricing model change (${odcrPlanHours(result.usedHours)} covered hours)`, text: odcrPlanCostText(result.change) },
      { label: `Unused reservations (${odcrPlanHours(result.unusedHours)} hours)`, text: odcrPlanCostText(result.unused) },
      { label: "Cost impact a month", text: odcrPlanCostText(result.costs), total: true },
    ],
  };
}

function odcrPlanCostDetailsText(line, quantity, choice) {
  const { note, items } = odcrPlanCostDetails(line, quantity, choice);
  return [...items.map((item) => `${item.label}: ${item.text}.`), note].filter(Boolean).join(" ");
}

function odcrPlanHourlyText(prices) {
  return prices ? prices.map(({ currency, hourly }) => hourly.toLocaleString(undefined, {
    style: "currency", currency, currencyDisplay: "code", minimumFractionDigits: 4, maximumFractionDigits: 4,
  })).join(" + ") : "Not available";
}

// Usage period and price sheet months behind the plan.
function odcrPlanSourcesText({ window: period, priceSheets }) {
  const months = [...new Set(priceSheets.map((sheet) => sheet.month))].sort()
    .map((month) => new Date(`${month}-01T00:00:00Z`).toLocaleDateString("en", { month: "long", year: "numeric", timeZone: "UTC" }));
  return `Based on usage from ${period.start} to ${period.end} (UTC)${months.length ? ` and price sheets of ${months.join(" and ")}` : ""}.`;
}

function odcrPlanRunning(line) {
  return line.slotUsage.reduce((total, usage) => total + usage, 0);
}

function odcrPlanQuantity(line, quantity, choice = ODCR_PLAN_DEFAULT_PRICE) {
  const running = odcrPlanRunning(line);
  const used = odcrPlanRunning({ slotUsage: line.slotUsage.slice(0, quantity) });
  const usedHours = used * ODCR_PLAN_MONTH_HOURS, unusedHours = (quantity - used) * ODCR_PLAN_MONTH_HOURS;
  return {
    quantity,
    usedHours,
    usage: quantity ? used / quantity : null,
    unusedHours,
    uncoveredHours: (running - used) * ODCR_PLAN_MONTH_HOURS,
    // Null, never 100%, when there is no usage to cover.
    covered: running > 0 ? used / running : null,
    ...odcrPlanCost(line, quantity, usedHours, unusedHours, choice) || { change: null, unused: null, costs: null },
  };
}

// Judged as displayed, so that "95%" is never shown in the color of a lower value.
// A line that shows no uncovered hour has nothing to look at, whatever its share.
function odcrPlanCoveredLevel({ covered, uncoveredHours }) {
  if (covered === null) return "";
  const shown = Math.round(covered * 1000) / 1000;
  if (shown >= ODCR_PLAN_COVERED.good) return "good";
  if (Math.round(uncoveredHours) === 0) return "";
  return shown >= ODCR_PLAN_COVERED.low ? "warn" : "low";
}

function odcrPlanCoveredText(covered) {
  return covered === null ? "—" : odcrPlanPercent(covered);
}

// Fixed, so that the scrolling table can't clip it. Placed above when there is no room below,
// from its bottom edge: a hint covering its own button would take the clicks.
function odcrPlanTooltipStyle(element) {
  const rect = element.getBoundingClientRect();
  const width = Math.min(340, window.innerWidth - 16), room = 230;
  return {
    left: `${Math.max(8, Math.min(rect.left - 12, window.innerWidth - width - 8))}px`,
    ...(rect.bottom + room < window.innerHeight || rect.top < room ? { top: `${rect.bottom + 6}px`, bottom: "auto" }
      : { top: "auto", bottom: `${window.innerHeight - rect.top + 6}px` }),
  };
}

// What one reservation more or less changes, risk first. `good` is null when nothing visible changes.
function odcrPlanImpact(line, quantity, delta, choice = ODCR_PLAN_DEFAULT_PRICE) {
  if (delta < 0 && quantity === 0) return { title: "No reservation to remove.", items: [] };
  const usage = line.slotUsage[delta > 0 ? quantity : quantity - 1] ?? 0;
  const before = odcrPlanQuantity(line, quantity, choice), after = odcrPlanQuantity(line, quantity + delta, choice);
  const percent = (value) => (value === null ? "—" : odcrPlanPercent(value));
  const item = (label, read, text, higherIsBetter, order = read) => {
    const [from, to] = [before, after].map((result) => text(read(result)));
    const [low, high] = [before, after].map(order);
    const up = from !== to && low !== null && high !== null && low !== high ? high > low : null;
    return { label, from, to, up, good: up === null ? null : up === higherIsBetter };
  };
  // Several currencies exist only for Historical, whose cost follows the unused hours.
  const order = (part) => (result) => (!result.costs || odcrPlanPrice(line, choice).unavailable ? null
    : result[part].length > 1 ? result.unusedHours : result[part][0].amount);
  const cost = (label, part) => item(label, (result) => result[part], odcrPlanCostText, false, order(part));
  return {
    title: `${delta > 0 ? "Add" : "Remove"} reservation ${delta > 0 ? quantity + 1 : quantity}, used ${odcrPlanPercent(usage)} of the time`,
    items: [
      item("Covered", (result) => result.covered, percent, true),
      item("Uncovered hours a month", (result) => result.uncoveredHours, odcrPlanHours, false),
      item("Usage", (result) => result.usage, percent, true),
      item("Unused hours a month", (result) => result.unusedHours, odcrPlanHours, false),
      ...(choice.model === "historical" ? [] : [cost("Pricing model change", "change"), cost("Cost of unused hours", "unused")]),
      cost("Cost impact a month", "costs"),
    ],
  };
}

function odcrPlanImpactText(line, quantity, delta, choice) {
  const { title, items } = odcrPlanImpact(line, quantity, delta, choice);
  return [title.replace(/\.$/, ""), ...items.map((item) => (item.from === item.to ? `${item.label} stays ${item.to}` : `${item.label} from ${item.from} to ${item.to}`))]
    .join(". ") + ".";
}

function odcrPlanTotals(lines, quantities, choice = ODCR_PLAN_DEFAULT_PRICE) {
  const totals = { quantity: 0, usage: null, unusedHours: 0, uncoveredHours: 0, covered: null, lowLines: 0, change: [], unused: [], costs: [], unpriced: 0, replaced: 0 };
  let running = 0;
  for (const line of lines) {
    const result = odcrPlanQuantity(line, quantities[line.lineId], choice);
    totals.quantity += result.quantity;
    totals.unusedHours += result.unusedHours;
    totals.uncoveredHours += result.uncoveredHours;
    running += odcrPlanRunning(line) * ODCR_PLAN_MONTH_HOURS;
    if (odcrPlanCoveredLevel(result) === "low") totals.lowLines++;
    if (result.costs === null) {
      totals.unpriced++;
      continue;
    }
    if (result.quantity && odcrPlanFallback(line, choice)) totals.replaced++;
    totals.change.push(...result.change);
    totals.unused.push(...result.unused);
  }
  if (running > 0) totals.covered = 1 - totals.uncoveredHours / running;
  if (totals.quantity) totals.usage = 1 - totals.unusedHours / (totals.quantity * ODCR_PLAN_MONTH_HOURS);
  Object.assign(totals, {
    change: odcrPlanSum(totals.change), unused: odcrPlanSum(totals.unused), costs: odcrPlanSum(totals.change, totals.unused),
  });
  return totals;
}

function odcrPlanTotalCostText(totals) {
  return totals.unpriced && !totals.costs.length ? "Not available" : odcrPlanCostText(totals.costs);
}

function odcrPlanReplacedText(totals, choice) {
  const label = odcrPlanPricingLabel({ ri1y: "sp1y", ri3y: "sp3y" }[choice.model]);
  return `${totals.replaced.toLocaleString()} ${totals.replaced === 1 ? "line uses" : "lines use"} ${label} instead`;
}

function odcrPlanUnpricedText(totals) {
  return `${totals.unpriced.toLocaleString()} ${totals.unpriced === 1 ? "line has" : "lines have"} no price`;
}

function odcrPlanDeployment(line) {
  if (line.physicalZone === null) return "Regional";
  return line.physicalZone === "unknown" ? "Unresolved" : `Phy Zone ${line.physicalZone}`;
}

function odcrPlanNeededSubscriptions(line) {
  const ids = [...line.contributions.flatMap((item) => item.resourceIds || [item.resourceId]), ...line.tooLittleHistory];
  return new Set(ids.map((id) => id.split("/")[2])).size;
}

function odcrPlanSharingWarning(line) {
  const count = odcrPlanNeededSubscriptions(line);
  return count > ODCR_PLAN_SHARED_SUBSCRIPTIONS
    ? `Used by ${count} subscriptions, but Azure shares a reservation with at most ${ODCR_PLAN_SHARED_SUBSCRIPTIONS - 1} others. It must be split.` : "";
}

// Regions with the most running hours first; lines keep their order within a region.
// Sizes missing the most hours come first, with their zones kept together. Based on the
// recommended quantities, so that lines never move while the user changes them.
function odcrPlanOrder(lines) {
  const groups = new Map();
  for (const line of lines) {
    line.group = [line.size.toLowerCase(), line.resourceId || line.subscriptionId || ""].join("|");
    if (!groups.has(line.group)) groups.set(line.group, { uncovered: 0, lines: [] });
    const group = groups.get(line.group);
    group.uncovered += odcrPlanQuantity(line, line.recommended.quantity).uncoveredHours;
    group.lines.push(line);
  }
  // Rounded as displayed, so that lines showing 0 keep their order by size.
  return [...groups.values()].sort((left, right) => Math.round(right.uncovered) - Math.round(left.uncovered))
    .flatMap((group) => group.lines);
}

function odcrPlanRegions(lines, rows) {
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
    region.hours += odcrPlanRunning(line);
    region.lines.push(line);
  }
  for (const region of regions.values()) region.lines = odcrPlanOrder(region.lines);
  // Frozen data isn't tracked by Alpine, which matters with thousands of lines.
  lines.forEach(Object.freeze);
  return [...regions.values()].map(Object.freeze).sort((left, right) => right.hours - left.hours || left.name.localeCompare(right.name));
}

// Resources to know about before reading the list: already reserved, then left out.
function odcrPlanNotices(result, rows) {
  const names = new Map(rows.map((row) => [row.id, coverageResourceName(row)]));
  const notice = (key, text, ids) => Object.freeze({ key, text, resources: Object.freeze(ids.map((id) => Object.freeze({ id, name: names.get(id) || id }))) });
  const excluded = new Set(result.excluded.flatMap((item) => item.resourceIds));
  const backed = rows.filter((row) => row.protection?.backedInstanceCount > 0 && !excluded.has(row.id)).map((row) => row.id);
  return [
    ...(backed.length ? [notice("backed", `${backed.length.toLocaleString()} ${backed.length === 1 ? "resource already has" : "resources already have"} reserved capacity. Existing capacity reservations are not deducted.`, backed)] : []),
    ...result.excluded.map((item) => notice(item.reason,
      `${item.resourceIds.length.toLocaleString()} excluded: ${ODCR_PLAN_EXCLUSIONS[item.reason] || item.reason}`, item.resourceIds)),
  ];
}

function odcrPlanNames(names) {
  const others = names.length - ODCR_PLAN_HEADER_NAMES;
  return names.slice(0, ODCR_PLAN_HEADER_NAMES).join(", ")
    + (others > 0 ? ` and ${others} ${others === 1 ? "other" : "others"}` : "");
}

// Subscriptions with the most selected resources first: usage isn't known per subscription.
function odcrPlanSubscriptions(rows) {
  const subscriptions = new Map();
  for (const row of rows) {
    const entry = subscriptions.get(row.subscriptionId) || { name: row.subscriptionName || row.subscriptionId, count: 0 };
    entry.count++;
    subscriptions.set(row.subscriptionId, entry);
  }
  return [...subscriptions.values()]
    .sort((left, right) => right.count - left.count || left.name.localeCompare(right.name)).map((entry) => entry.name);
}

function odcrPlanLineNotes(line) {
  const notes = [odcrPlanSharingWarning(line)].filter(Boolean);
  const { low, high } = line.recommended;
  if (line.recommended.source === "estimate") {
    const reasons = [...new Set(line.metricsIssues.map((issue) => ODCR_PLAN_METRIC_ISSUES[issue.reason] || issue.reason))];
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

function odcrPlanWarningText(warning, definitions = []) {
  if (warning.code === "billedHours") return "Some billing records had no usable hours, so real usage can be higher.";
  const label = definitions.find((definition) => definition.key === warning.code)?.label || warning.code;
  return `Prerequisite ${warning.status === "Failed" ? "not met" : "not verified"}: ${label}.`;
}

function prepareOdcrPlan(data) {
  const defect = () => { throw new Error("Capacity reservation plan response contract is invalid."); };
  const count = (value) => Number.isInteger(value) && value >= 0;
  const finite = (value) => typeof value === "number" && Number.isFinite(value);
  const amounts = (values) => Array.isArray(values) && values.length > 0
    && values.every((value) => typeof value.currency === "string" && finite(value.hourly));
  const price = (option) => (typeof option?.unavailable === "string" ? !option.fallback || price(option.fallback)
    : amounts(option?.coveredChange) && amounts(option?.unused));
  if (!data?.window || typeof data.window.start !== "string" || typeof data.window.end !== "string" || !Array.isArray(data.lines)
      || !Array.isArray(data.excluded) || !Array.isArray(data.tooLittleHistory) || !Array.isArray(data.priceSheets)
      || data.existingReservationsDeducted !== false) defect();
  const ids = new Set();
  for (const line of data.lines) {
    const recommended = line.recommended;
    if (typeof line.lineId !== "string" || ids.has(line.lineId) || !recommended || !count(recommended.quantity)
        || !count(recommended.low) || !count(recommended.high)
        || !["billing", "metrics", "estimate"].includes(recommended.source)
        || !Array.isArray(line.slotUsage) || !line.slotUsage.every((usage) => finite(usage) && usage >= 0 && usage <= 1)
        || !ODCR_PLAN_PRICING.every(({ value }) => price(line.pricing?.[value]))
        || ![line.pricingMix, line.contributions, line.warnings, line.metricsIssues, line.tooLittleHistory].every(Array.isArray)) defect();
    ids.add(line.lineId);
  }
  return data;
}

// Small amounts stay visible: a nonzero value never reads as 0.
function odcrPlanAmount(value) {
  return value > 0 && value < 0.05 ? `<${(0.1).toLocaleString()}` : value.toLocaleString(undefined, { maximumFractionDigits: 1 });
}

function odcrPlanHoursText(value) {
  const amount = odcrPlanAmount(value);
  return `${amount} ${amount === "1" ? "hour" : "hours"}`;
}

function odcrPlanDayText(time) {
  return new Date(time).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" });
}

// Hours per day; null for a day without complete billing data.
function odcrPlanDays(graph, quantity) {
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

function odcrPlanChartOption(graph, quantity) {
  const daily = graph.intervalMinutes >= 1440;
  const step = graph.intervalMinutes * 60000;
  const start = Date.parse(`${graph.start}T00:00:00Z`);
  const days = odcrPlanDays(graph, quantity);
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
        const title = `<strong>${odcrPlanDayText(time)}</strong>`;
        if (!day || average === null) return `${title}<br>No complete billing data`;
        const whole = `${title}<br>${odcrPlanHoursText(day.running)} running`
          + (day.running > 0 ? `<br>${day.uncovered > 0 ? `${odcrPlanHoursText(day.uncovered)} not covered` : "All covered"}` : "");
        if (daily) return whole;
        const hour = new Date(time).toISOString().slice(11, 16);
        return `${whole}<br><br><strong>At ${hour} UTC</strong><br>${odcrPlanAmount(average)} running on average`
          + (peak === null ? "" : `<br>${odcrPlanAmount(peak)} at most`);
      },
    },
    series,
  };
}

function odcrPlanChartSummary(graph, quantity) {
  const days = odcrPlanDays(graph, quantity).filter(Boolean);
  if (!days.length) return "No complete billing data for this period.";
  const ran = days.filter((day) => day.running > 0);
  if (!ran.length) return "Nothing ran in this period.";
  const running = ran.reduce((total, day) => total + day.running, 0);
  // Hours a month are left to the list, which scales a recent resource to a full month.
  const peak = Math.max(0, ...(graph.peak || []).map((value) => value ?? 0));
  const uncovered = days.filter((day) => day.uncovered >= 0.05);
  const worst = uncovered.reduce((left, day) => (!left || day.uncovered > left.uncovered ? day : left), null);
  const on = uncovered.length === days.length ? "every day" : `on ${uncovered.length} of ${days.length} days`;
  return (ran.length === days.length ? `Ran every day, ${odcrPlanAmount(running / days.length / 24)} on average`
    : `Ran on ${ran.length} of ${days.length} days`)
    + `${peak ? `, up to ${odcrPlanAmount(peak)} at once` : ""}. `
    + (worst ? `With ${quantity} reserved, there are uncovered hours ${on}, up to ${odcrPlanHoursText(worst.uncovered)} in a day (${odcrPlanDayText(worst.time)}). `
      : `With ${quantity} reserved, all of it is covered. `)
    + ({
      metrics: "Based on Azure Monitor metrics.",
      billing: "Based on daily billing: the time of day and how many ran at once aren't known.",
      mixed: "Part-time instances without metrics are spread evenly over each day.",
    }[graph.source] || "");
}

function createOdcrPlanFeature() {
  return {
    odcrPlan: null,
    _odcrPlanRequests: createLatestRequest(),
    _odcrPlanReturnFocus: null,
    _odcrPlanChart: null,
    _odcrPlanChartElement: null,

    planOdcrResources(rows, trigger) {
      return this.openOdcrPlan([...rows], trigger, this.vmMetadata?.odcrRequirements?.definitions || []);
    },

    openOdcrPlanMenu(trigger) {
      const item = (label, rows) => ({
        label: `${label} (${rows.length.toLocaleString()})`,
        disabled: !rows.length,
        action: () => this.planOdcrResources(rows, trigger),
      });
      this.openCopyMenu([
        item("All filtered resources", this.filteredVms),
        item("Selected resources", this.vms.filter((vm) => this.isVmSelected(vm))),
      ], trigger, "left");
    },

    async openOdcrPlan(rows, trigger = null, definitions = []) {
      if (!rows.length) return;
      this.closeCopyMenu(false);
      this.closeOdcrPlan(false);
      const request = this._odcrPlanRequests.begin();
      const current = () => this._odcrPlanRequests.isCurrent(request.id);
      this._odcrPlanReturnFocus = trigger;
      this.odcrPlan = {
        key: request.id, rows, definitions, id: null, status: "running", label: "Checking access", complete: null, error: "",
        result: null, notices: [], regions: [], quantities: {}, expanded: null, graphs: {}, graphError: "",
        sharing: "all", pendingSharing: "", sharingError: "", shown: {}, price: { ...ODCR_PLAN_DEFAULT_PRICE },
      };
      try {
        // Not aborted on close: the answer holds the ID needed to discard it.
        const started = await requestJson("/api/odcr/plans", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ resourceIds: rows.map((row) => row.id) }),
        });
        if (!current()) {
          this._discardOdcrPlan(started.planId);
          return;
        }
        this.odcrPlan.id = started.planId;
        const url = `/api/odcr/plans/${started.planId}`;
        for (;;) {
          const status = await requestJson(url, { signal: request.signal });
          if (!current()) return;
          if (status.status === "ready") break;
          if (status.status !== "running") throw new Error(status.error?.message || "The plan failed.");
          this.odcrPlan.label = status.progress.label;
          this.odcrPlan.complete = status.progress.complete;
          await new Promise((resolve) => setTimeout(resolve, ODCR_PLAN_POLL_MS));
          if (!current()) return;
        }
        const result = prepareOdcrPlan(await requestJson(`${url}/shopping-list?sharing=all`, { signal: request.signal }));
        if (!current()) return;
        this._applyOdcrPlanList(result, "all");
        this.odcrPlan.status = "ready";
      } catch (error) {
        if (error?.name === "AbortError" || !current()) return;
        this.odcrPlan.status = "failed";
        this.odcrPlan.error = error.message || String(error);
      }
    },

    _applyOdcrPlanList(result, sharing) {
      const plan = this.odcrPlan;
      this._disposeOdcrPlanChart();
      Object.assign(plan, {
        sharing, pendingSharing: "", shown: {}, expanded: null, graphs: {}, graphError: "",
        quantities: Object.fromEntries(result.lines.map((line) => [line.lineId, line.recommended.quantity])),
        notices: odcrPlanNotices(result, plan.rows), regions: odcrPlanRegions(result.lines, plan.rows), result: Object.freeze(result),
      });
    },

    async changeOdcrPlanSharing(select) {
      const plan = this.odcrPlan, sharing = select.value;
      if (this.odcrPlanEdited && !confirm("Change how reservations are shared? Your changed quantities will be reset.")) {
        select.value = plan.pendingSharing || plan.sharing;
        return;
      }
      plan.sharingError = "";
      plan.pendingSharing = sharing === plan.sharing ? "" : sharing;
      if (!plan.pendingSharing) return;
      const current = () => this.odcrPlan?.key === plan.key && this.odcrPlan.pendingSharing === sharing;
      try {
        const result = prepareOdcrPlan(await requestJson(`/api/odcr/plans/${plan.id}/shopping-list?sharing=${sharing}`));
        if (current()) this._applyOdcrPlanList(result, sharing);
      } catch (error) {
        if (!current()) return;
        plan.pendingSharing = "";
        plan.sharingError = `The list couldn't be changed: ${error.message || error}`;
      }
    },

    odcrPlanShownLines(region) {
      const { lines } = region;
      let count = this.odcrPlan?.shown[region.location] || ODCR_PLAN_REGION_LINES;
      while (count < lines.length && lines[count].group === lines[count - 1].group) count++;
      return lines.slice(0, count);
    },

    odcrPlanRegionTotal(region) {
      return odcrPlanTotals(region.lines, this.odcrPlan?.quantities || {}, this.odcrPlan?.price);
    },

    showMoreOdcrPlanLines(region) {
      this.odcrPlan.shown[region.location] = this.odcrPlanShownLines(region).length + ODCR_PLAN_REGION_LINES;
    },

    get odcrPlanSharingWarning() {
      const count = (this.odcrPlan?.result?.lines || []).filter(odcrPlanSharingWarning).length;
      return count ? `${count} ${count === 1 ? "line needs" : "lines need"} more than the 100 other subscriptions Azure can share a reservation with, and must be split. Expand a line to see its number.` : "";
    },

    _discardOdcrPlan(id) {
      if (id) requestResponse(`/api/odcr/plans/${id}`, { method: "DELETE", keepalive: true }).catch(() => {});
    },

    get odcrPlanEdited() {
      const plan = this.odcrPlan;
      return !!plan?.result?.lines.some((line) => plan.quantities[line.lineId] !== line.recommended.quantity);
    },

    requestCloseOdcrPlan() {
      if (this.odcrPlanEdited && !confirm("Close this plan? Your changed quantities will be lost.")) return;
      this.closeOdcrPlan();
    },

    closeOdcrPlan(restoreFocus = true) {
      if (!this.odcrPlan) return;
      this.closeCopyMenu(false);
      this._odcrPlanRequests.cancel();
      this._discardOdcrPlan(this.odcrPlan.id);
      this._disposeOdcrPlanChart();
      const trigger = this._odcrPlanReturnFocus;
      this.odcrPlan = null;
      this._odcrPlanReturnFocus = null;
      if (restoreFocus) this.$nextTick(() => { if (!this.odcrPlan && trigger?.isConnected) trigger.focus(); });
    },

    get odcrPlanTitle() {
      const rows = this.odcrPlan?.rows || [];
      return rows.length === 1 ? "Capacity reservation plan" : `Capacity reservation plan: ${rows.length.toLocaleString()} resources`;
    },

    get odcrPlanHeader() {
      const { regions = [], rows = [] } = this.odcrPlan || {};
      const field = (label, names) => ({ label, text: odcrPlanNames(names), title: names.join(", ") });
      const known = [...new Set(rows.map(locationDisplay))];
      // Several regions are only ordered once the result is known.
      const region = regions.length || known.length === 1
        ? field("Region", regions.length ? regions.map((item) => item.name) : known)
        : { label: "Region", text: `${known.length} regions`, title: known.join(", ") };
      const shared = [field("Subscription", odcrPlanSubscriptions(rows)), region];
      return rows.length === 1
        ? [field("Resource group", [rows[0].resourceGroup]), ...shared, field("Size", [rows[0].vmSize || "—"])] : shared;
    },

    get odcrPlanTotal() {
      const plan = this.odcrPlan;
      return odcrPlanTotals(plan?.result?.lines || [], plan?.quantities || {}, plan?.price);
    },

    odcrPlanResourceName(id) {
      const row = this.odcrPlan?.rows.find((item) => item.id === id);
      return row ? coverageResourceName(row) : id;
    },

    changeOdcrPlanQuantity(line, delta) {
      this.setOdcrPlanQuantity(line, this.odcrPlan.quantities[line.lineId] + delta);
    },

    setOdcrPlanQuantity(line, quantity) {
      if (quantity < 0) return;
      this.odcrPlan.quantities[line.lineId] = quantity;
      if (this.odcrPlan.expanded === line.lineId) this.renderOdcrPlanChart();
    },

    async toggleOdcrPlanLine(line) {
      const plan = this.odcrPlan;
      this._disposeOdcrPlanChart();
      plan.graphError = "";
      plan.expanded = plan.expanded === line.lineId ? null : line.lineId;
      if (!plan.expanded || plan.graphs[line.lineId]) return;
      const id = plan.id;
      try {
        const graph = await requestJson(
          `/api/odcr/plans/${id}/running-count?sharing=${plan.sharing}&lineId=${encodeURIComponent(line.lineId)}`,
        );
        if (this.odcrPlan?.id === id) this.odcrPlan.graphs[line.lineId] = graph;
      } catch (error) {
        if (this.odcrPlan?.id === id && this.odcrPlan.expanded === line.lineId) {
          this.odcrPlan.graphError = `The graph couldn't be loaded: ${error.message || error}`;
        }
      }
    },

    // The region and column headers stick below this block, whose height depends on its messages.
    pinOdcrPlanTotals(element) {
      const body = element.closest(".odcr-plan-body");
      new ResizeObserver(() => body.style.setProperty("--pinned", `${Math.floor(element.getBoundingClientRect().height)}px`)).observe(element);
    },

    mountOdcrPlanChart(element) {
      this._disposeOdcrPlanChart();
      this._odcrPlanChartElement = element;
      this._odcrPlanChart = createEchartsAdapter();
      this.$nextTick(() => this.renderOdcrPlanChart());
    },

    renderOdcrPlanChart() {
      const plan = this.odcrPlan;
      const graph = plan?.graphs[plan.expanded];
      if (!graph || !this._odcrPlanChartElement?.isConnected) return;
      this._odcrPlanChart.render(
        this._odcrPlanChartElement, odcrPlanChartOption(graph, plan.quantities[plan.expanded]),
      );
    },

    _disposeOdcrPlanChart() {
      this._odcrPlanChart?.dispose();
      this._odcrPlanChart = null;
      this._odcrPlanChartElement = null;
    },

    odcrPlanKeydown(event) {
      if (this.copyMenuKeydown(event)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        this.requestCloseOdcrPlan();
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
