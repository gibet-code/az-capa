function odcrTooltipStyle(element, text) {
  const rect = element.getBoundingClientRect();
  const width = Math.min(280, window.innerWidth - 16);
  const height = Math.min(window.innerHeight - 16, 40 + Math.ceil(String(text).length / Math.max(10, width / 7)) * 18);
  return {
    left: `${Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8))}px`,
    top: `${rect.bottom + height + 6 < window.innerHeight ? rect.bottom + 6 : Math.max(8, rect.top - height - 6)}px`,
  };
}

function prepareOdcrPlan(data) {
  const count = (value) => Number.isInteger(value) && value >= 0;
  const metadata = data?.metadata;
  const ids = new Set(Array.isArray(data?.value) ? data.value.map((row) => row?.id) : []);
  if (metadata?.schemaVersion !== 2 || !Array.isArray(data.value) || data.count !== data.value.length
      || ids.size !== data.value.length || ![...ids].every((id) => typeof id === "string" && id)
      || !count(metadata.exclusions?.avdVms) || !count(metadata.exclusions?.databricksResources)
      || typeof metadata.scopeNotice !== "string") throw new Error("ODCR Plan response contract is invalid.");
  return prepareCoveragePrerequisites(data.value, metadata);
}

function createOdcrPlanFeature() {
  return {
    odcrPlanRows: [],
    odcrPlanMetadata: null,
    odcrPlanSelected: {},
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
      this.closeOdcrSimulation(false);
      this.odcrPlanRows = [];
      this.odcrPlanFilteredRows = [];
      this.odcrPlanPageRows = [];
      this.odcrPlanMetadata = null;
      this.odcrPlanSelected = {};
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
      this.odcrPlanSelected = {};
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

    isOdcrPlanSelected(row) {
      return this.odcrPlanSelected[row.id] === true;
    },

    setOdcrPlanSelected(rows, selected) {
      const next = { ...this.odcrPlanSelected };
      for (const row of rows) {
        if (selected) next[row.id] = true;
        else delete next[row.id];
      }
      this.odcrPlanSelected = next;
    },

    get odcrPlanSelectedCount() {
      return Object.keys(this.odcrPlanSelected).length;
    },

    get odcrPlanPageSelected() {
      return this.odcrPlanPageRows.length > 0 && this.odcrPlanPageRows.every((row) => this.isOdcrPlanSelected(row));
    },

    get odcrPlanPagePartlySelected() {
      return !this.odcrPlanPageSelected && this.odcrPlanPageRows.some((row) => this.isOdcrPlanSelected(row));
    },

    simulateOdcrPlan(rows, trigger) {
      return this.openOdcrSimulation([...rows], trigger, this.odcrPlanMetadata?.odcrRequirements?.definitions || []);
    },

    openOdcrPlanSimulateMenu(trigger) {
      const item = (label, rows) => {
        const tooMany = rows.length > ODCR_SIMULATION_MAX_RESOURCES;
        return {
          label: `${label} (${rows.length.toLocaleString()}${tooMany ? `, maximum ${ODCR_SIMULATION_MAX_RESOURCES}` : ""})`,
          disabled: !rows.length || tooMany,
          action: () => this.simulateOdcrPlan(rows, trigger),
        };
      };
      this.openCopyMenu([
        item("All filtered resources", this.odcrPlanFilteredRows),
        item("Selected resources", this.odcrPlanRows.filter((row) => this.isOdcrPlanSelected(row))),
      ], trigger, "left");
    },

    odcrPlanLoadedSummaryText() {
      if (this.odcrPlanLoadDurationMs === null || this.odcrPlanLoadedAt === null) return "";
      const duration = this.odcrPlanLoadDurationMs < 1000
        ? `${Math.round(this.odcrPlanLoadDurationMs)} ms`
        : `${(this.odcrPlanLoadDurationMs / 1000).toFixed(1)} s`;
      return `${this.odcrPlanRows.length} resources loaded in ${duration}, ${this.relativeTimeText(this.odcrPlanLoadedAt)}`;
    },
  };
}
