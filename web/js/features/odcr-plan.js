function odcrPlanNumber(value, digits = 2) {
  if (value === null || value === undefined) return "—";
  if (value !== 0 && Math.abs(value) < 10 ** -digits) return `${value < 0 ? "-" : ""}<${(10 ** -digits).toFixed(digits)}`;
  return value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function odcrPlanHoursCell(hours) {
  return {
    text: odcrPlanNumber(hours.value),
    warning: hours.state === "complete" ? "" :
      `Hours ${hours.state === "partial" ? "Partial" : "Unavailable"}${hours.reasons.length ? ": " + hours.reasons.join("; ") : ""}`,
    hintOpen: false,
  };
}

function odcrPlanDrawerCaveats(caveats) {
  const informational = [
    "History follows logical ARM identity, not proven resource incarnation. Name/ID reuse and current membership do not prove historical ownership or concurrency.",
    "AKS history requires unique subscription/node-resource-group/historical-pool-name evidence; replaced models can contribute as logical pool continuity.",
  ];
  return caveats.filter((caveat) => !informational.includes(caveat));
}

function odcrPlanTooltipStyle(element, text) {
  const rect = element.getBoundingClientRect();
  const width = Math.min(280, window.innerWidth - 16);
  const height = Math.min(window.innerHeight - 16, 40 + Math.ceil(String(text).length / Math.max(10, width / 7)) * 18);
  return {
    left: `${Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8))}px`,
    top: `${rect.bottom + height + 6 < window.innerHeight ? rect.bottom + 6 : Math.max(8, rect.top - height - 6)}px`,
  };
}

function prepareOdcrPlan(data) {
  const defect = () => { throw new Error("ODCR Plan response contract is invalid."); };
  const states = ["complete", "partial", "unavailable"];
  const finite = (value) => typeof value === "number" && Number.isFinite(value);
  const count = (value) => Number.isInteger(value) && value >= 0;
  const strings = (value) => Array.isArray(value) && value.every((item) => typeof item === "string");
  const hoursValid = (hours) => hours && states.includes(hours.state) && strings(hours.reasons)
    && (hours.state === "unavailable" ? hours.value === null : finite(hours.value));
  const costsValid = (costs) => Array.isArray(costs) && costs.every((cost) =>
    typeof cost.currency === "string" && cost.currency.length > 0 && finite(cost.amount)
  ) && new Set(costs.map((cost) => cost.currency)).size === costs.length;
  const observationValid = (item) => item && hoursValid(item.hours) && costsValid(item.costs)
    && states.includes(item.coverageState) && count(item.observationCount);
  const metadata = data?.metadata;
  if (!metadata || metadata.schemaVersion !== 1 || !Array.isArray(data.value)
      || data.count !== data.value.length || !data.details || Array.isArray(data.details)
      || !["unavailable", "empty", "available"].includes(metadata.projectionState)
      || !states.includes(metadata.coverage?.state) || !Array.isArray(metadata.coverage.days)
      || !strings(metadata.coverage.completeDates) || !strings(metadata.coverage.partialDates)
      || !strings(metadata.coverage.unavailableDates) || !count(metadata.coverage.sourceCount)
      || !count(metadata.exclusions?.avdVms) || !count(metadata.exclusions?.databricksResources)
      || typeof metadata.scopeNotice !== "string"
      || !(metadata.window === null || (typeof metadata.window?.start === "string"
        && typeof metadata.window.end === "string" && metadata.window.days === 30))) defect();
  if (!metadata.coverage.days.every((day) => typeof day.date === "string" && states.includes(day.state)
      && count(day.coveredSourceCount) && count(day.sourceCount))) defect();
  const buckets = ["PAYG", "RI 1y", "RI 3y", "SP 1y", "SP 3y", "Spot", "Unknown"];
  const ids = new Set();
  for (const row of data.value) {
    const detail = data.details[row.id];
    if (typeof row.id !== "string" || !row.id || ids.has(row.id) || !observationValid(row.period)
        || !detail?.configuration || !strings(detail.caveats) || !Array.isArray(detail.daily)
        || !Array.isArray(detail.pricingMix) || detail.pricingMix.length !== buckets.length
        || !(detail.percentageReason === null || typeof detail.percentageReason === "string")) defect();
    ids.add(row.id);
    if (!detail.daily.every((day) => typeof day.date === "string" && observationValid(day)
        && ["complete", "unavailable"].includes(day.distinctInstances?.state)
        && (day.distinctInstances.state === "complete" ? count(day.distinctInstances.value)
          : day.distinctInstances.value === null)
        && (day.distinctInstances.reason === null || typeof day.distinctInstances.reason === "string"))) defect();
    if (new Set(detail.pricingMix.map((mix) => mix.bucket)).size !== buckets.length
        || !detail.pricingMix.every((mix) => buckets.includes(mix.bucket) && hoursValid(mix.hours)
          && costsValid(mix.costs) && (mix.percentage === null || finite(mix.percentage)))) defect();
    if (metadata.window === null && (detail.daily.length || row.period.coverageState !== "unavailable"
        || row.period.hours.state !== "unavailable")) defect();
  }
  if (Object.keys(data.details).some((id) => !ids.has(id))) defect();
  const prepared = prepareCoveragePrerequisites(data.value, metadata);
  const freeze = (value) => {
    if (value && typeof value === "object" && !Object.isFrozen(value)) {
      Object.values(value).forEach(freeze);
      Object.freeze(value);
    }
    return value;
  };
  return { ...prepared, details: freeze(data.details) };
}

function createOdcrPlanFeature() {
  return {
    odcrPlanRows: [],
    odcrPlanMetadata: null,
    odcrPlanDetails: {},
    odcrPlanLoading: false,
    odcrPlanLoaded: false,
    odcrPlanLoadDurationMs: null,
    odcrPlanLoadedAt: null,
    odcrPlanError: "",
    odcrPlanSearch: "",
    odcrPlanZoneMode: "logical",
    odcrPlanFilteredRows: [],
    odcrPlanPageRows: [],
    odcrPlanPage: 1,
    odcrPlanPageSize: 20,
    odcrPlanPageCount: 1,
    odcrPlanDrawer: null,
    _odcrPlanReturnFocus: null,
    _odcrPlanRequests: createLatestRequest(),
    odcrPlanFilters: [
      ...[["subscriptionId", "Subscription"], ["resourceGroup", "Resource group"], ["location", "Region"],
        ["deploymentType", "Deployment"], ["vmSize", "Size"], ["resourceType", "Resource type"],
        ["odcrSupportabilityStatus", "Prerequisite status"]].map(([key, label]) => ({
        key, label, searchable: !["deploymentType", "resourceType", "odcrSupportabilityStatus"].includes(key),
        showSelectAll: true, options: [], selected: [],
      })),
    ],

    invalidateOdcrPlan() {
      this._odcrPlanRequests.cancel();
      this.closeOdcrPlanDrawer(false);
      this.odcrPlanRows = [];
      this.odcrPlanFilteredRows = [];
      this.odcrPlanPageRows = [];
      this.odcrPlanMetadata = null;
      this.odcrPlanDetails = {};
      this.odcrPlanLoaded = false;
      this.odcrPlanLoadDurationMs = null;
      this.odcrPlanLoadedAt = null;
      this.odcrPlanLoading = false;
      this.odcrPlanError = "";
      this.odcrPlanPage = 1;
      this.odcrPlanPageCount = 1;
    },

    async loadOdcrPlan(resetLocalSubscription = false) {
      this.invalidateOdcrPlan();
      const request = this._odcrPlanRequests.begin();
      const startedAt = performance.now();
      this.odcrPlanLoading = true;
      try {
        const data = await requestJson("/api/odcr/plan", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(this.globalScopeRequest()), signal: request.signal,
        });
        if (!this._odcrPlanRequests.isCurrent(request.id)) return;
        const prepared = prepareOdcrPlan(data);
        this.odcrPlanMetadata = prepared.metadata;
        this.odcrPlanRows = prepared.rows;
        this.odcrPlanDetails = prepared.details;
        this.odcrPlanFilters = syncBusinessContextFilters(this.odcrPlanFilters, prepared.metadata);
        seedResourceTableFilterOptions(this.odcrPlanFilters, prepared.metadata, prepared.rows, resetLocalSubscription);
        setTableFilterOptions(this.odcrPlanFilters, "vmSize", distinctTableOptions(prepared.rows, "vmSize"));
        setTableFilterOptions(this.odcrPlanFilters, "resourceType", COVERAGE_RESOURCE_TYPES);
        setTableFilterOptions(this.odcrPlanFilters, "odcrSupportabilityStatus",
          [...new Set(prepared.rows.map((row) => row.odcrSupportabilityStatus ?? "Not implemented"))]
            .map((value) => ({ value, label: value })));
        this.seedOdcrPlanDeploymentOptions();
        this.rebuildOdcrPlanView();
        this.odcrPlanLoaded = true;
        this.odcrPlanLoadDurationMs = performance.now() - startedAt;
        this.odcrPlanLoadedAt = Date.now();
      } catch (error) {
        if (error?.name === "AbortError" || !this._odcrPlanRequests.isCurrent(request.id)) return;
        this.odcrPlanError = `Failed to load ODCR Plan: ${error.message || error}`;
        this.notify(this.odcrPlanError);
      } finally {
        if (this._odcrPlanRequests.isCurrent(request.id)) this.odcrPlanLoading = false;
        this._odcrPlanRequests.finish(request.id);
      }
    },

    get odcrPlanBusinessContextFields() { return businessContextFields(this.odcrPlanMetadata); },

    seedOdcrPlanDeploymentOptions() {
      setTableFilterOptions(this.odcrPlanFilters, "deploymentType",
        [...new Set(this.odcrPlanRows.flatMap((row) => coverageDeploymentValues(row, this.odcrPlanZoneMode)))]
          .sort((left, right) => left.localeCompare(right, undefined, { numeric: true }))
          .map((value) => ({ value, label: value.startsWith("Zone ") ?
            `${this.odcrPlanZoneMode === "logical" ? "Log" : "Phy"} ${value}` : value })), true);
    },

    toggleOdcrPlanZones() {
      this.odcrPlanZoneMode = this.odcrPlanZoneMode === "logical" ? "physical" : "logical";
      this.seedOdcrPlanDeploymentOptions();
      this.rebuildOdcrPlanView();
    },

    odcrPlanDeployment(row) {
      const values = coverageDeploymentValues(row, this.odcrPlanZoneMode);
      return values[0].startsWith("Zone ") ?
        `${this.odcrPlanZoneMode === "logical" ? "Log" : "Phy"} Zone ${values.map((value) => value.slice(5)).join(", ")}` : values[0];
    },

    rebuildOdcrPlanView() {
      this.closeCopyMenu(false);
      const rows = filterTableRows(this.odcrPlanRows, this.odcrPlanFilters, (row, filter) => {
        if (filter.businessContextKey) return matchesBusinessContextFilter(filter, row);
        if (filter.key === "deploymentType") return coverageDeploymentValues(row, this.odcrPlanZoneMode)
          .some((value) => filter.selected.includes(value));
        return filter.selected.includes(row[filter.key] ?? "Not implemented");
      });
      this.odcrPlanFilteredRows = searchTableRows(rows, this.odcrPlanSearch, (row) => [
        coverageResourceName(row), coverageResourceTypeLabel(row), row.subscriptionId, row.subscriptionName,
        row.resourceGroup, row.location, row.locationDisplayName, row.vmSize, this.odcrPlanDeployment(row),
        row.odcrSupportabilityStatus, ...this.odcrPlanBusinessContextFields.map((field) => businessContextValue(row, field.key)),
      ]);
      this.odcrPlanPageCount = Math.max(1, Math.ceil(this.odcrPlanFilteredRows.length / this.odcrPlanPageSize));
      this.setOdcrPlanPage(1);
    },

    setOdcrPlanPage(page) {
      this.closeCopyMenu(false);
      this.odcrPlanPage = Math.max(1, Math.min(this.odcrPlanPageCount, page));
      this.odcrPlanPageRows = paginateTableRows(this.odcrPlanFilteredRows, this.odcrPlanPage, this.odcrPlanPageSize);
    },

    setOdcrPlanPageSize(value) {
      const size = Number(value);
      if (![20, 50, 100, 200].includes(size)) return;
      this.odcrPlanPageSize = size;
      this.rebuildOdcrPlanView();
    },

    resetOdcrPlanFilters() {
      this.odcrPlanSearch = "";
      for (const filter of this.odcrPlanFilters) filter.selected = filter.options.map((option) => option.value);
      this.rebuildOdcrPlanView();
    },

    get odcrPlanFiltersActive() {
      return !!this.odcrPlanSearch.trim() || this.odcrPlanFilters.some((filter) => filter.selected.length !== filter.options.length);
    },

    odcrPlanCost(cost) {
      const value = cost.amount;
      if (value !== 0 && Math.abs(value) < 0.01) return `${cost.currency} ${odcrPlanNumber(value)}`;
      return formatCurrencyAmount(value, cost.currency, "code");
    },

    odcrPlanCoverageLabel(state) {
      return state === "complete" ? "Complete" : state === "partial" ? "Partial" : "Unavailable";
    },

    odcrPlanLoadedSummaryText() {
      if (this.odcrPlanLoadDurationMs === null || this.odcrPlanLoadedAt === null) return "";
      const duration = this.odcrPlanLoadDurationMs < 1000
        ? `${Math.round(this.odcrPlanLoadDurationMs)} ms`
        : `${(this.odcrPlanLoadDurationMs / 1000).toFixed(1)} s`;
      return `${this.odcrPlanRows.length} resources loaded in ${duration}, ${this.relativeTimeText(this.odcrPlanLoadedAt)}`;
    },

    get odcrPlanObservationNotice() {
      const metadata = this.odcrPlanMetadata;
      if (!metadata) return "";
      const window = metadata.window;
      const period = window ? `${window.start} → ${window.end} (30 calendar days, UTC)` : "No observation window";
      const projection = metadata.projectionState === "unavailable" ? "Projection unavailable"
        : metadata.projectionState === "empty" ? "Projection has no committed snapshots" : "Published historical projection";
      return `${period} · Coverage: ${this.odcrPlanCoverageLabel(metadata.coverage.state)} · ${projection} · Published: ${this.formatDateTime(metadata.publishedAt)} · Oldest source: ${this.formatDateTime(metadata.coverage.oldestPublishedAt)}`;
    },

    openOdcrPlanDrawer(row, trigger) {
      if (!this.odcrPlanLoaded || !this.odcrPlanRows.includes(row)) return;
      this.closeCopyMenu(false);
      this._odcrPlanReturnFocus = trigger;
      const detail = this.odcrPlanDetails[row.id];
      this.odcrPlanDrawer = {
        row, detail, metadata: this.odcrPlanMetadata,
        caveats: odcrPlanDrawerCaveats(detail.caveats),
        showDistinctInstances: row.resourceType !== "microsoft.compute/virtualmachines",
      };
    },

    focusOdcrPlanDrawer(control, resourceId) {
      if (this.odcrPlanDrawer?.row.id === resourceId && control?.isConnected) control.focus({ preventScroll: true });
    },

    closeOdcrPlanDrawer(restoreFocus = true) {
      this.closeCopyMenu(false);
      const trigger = this._odcrPlanReturnFocus;
      this.odcrPlanDrawer = null;
      this._odcrPlanReturnFocus = null;
      if (restoreFocus) this.$nextTick(() => { if (!this.odcrPlanDrawer && trigger?.isConnected) trigger.focus(); });
    },

    odcrPlanDrawerKeydown(event) {
      if (this.copyMenuKeydown(event)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        this.closeOdcrPlanDrawer();
      }
      if (event.key !== "Tab") return;
      const controls = [...event.currentTarget.querySelectorAll(
        'button:not([disabled]), a[href], summary, [tabindex="0"]'
      )].filter((element) => element.getClientRects().length);
      const first = controls[0], last = controls.at(-1);
      if (event.shiftKey && event.target === first || !event.shiftKey && event.target === last) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    },
  };
}
