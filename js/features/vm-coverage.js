const COVERAGE_RESOURCE_TYPES = Object.freeze([
  { value: "microsoft.compute/virtualmachines", label: "Virtual machines" },
  { value: "microsoft.compute/virtualmachinescalesets", label: "Uniform VM scale sets" },
  { value: "microsoft.containerservice/managedclusters/agentpools", label: "AKS node pools" },
]);

function coverageResourceTypeLabel(row) {
  return COVERAGE_RESOURCE_TYPES.find((type) => type.value === row.resourceType)?.label || row.resourceType;
}

function coverageResourceName(row) {
  return row.typeDetails?.clusterName ? `${row.typeDetails.clusterName} / ${row.name}` : row.name;
}

function coverageDeploymentValues(row, mode) {
  if (!Array.isArray(row.logicalZones)) return ["Unresolved"];
  if (!row.logicalZones.length) return ["Regional"];
  const zones = mode === "physical" ? row.physicalZones : row.logicalZones;
  return zones ? zones.map((zone) => `Zone ${zone}`)
    .sort((left, right) => left.localeCompare(right, undefined, { numeric: true })) : ["Unresolved"];
}

function coverageCrgWarning(row, protectionDetails = null) {
  const resource = protectionDetails?.resources[row.id];
  if (resource && row.resourceType === COVERAGE_RESOURCE_TYPES[2].value) {
    const records = coverageConfigurationDifferences(row, protectionDetails);
    return records.length ? `${coverageConfigurationHeading(row, records)}. Click to see details.` : "";
  }
  return "";
}

function coverageConfigurationDifferences(vm, protectionDetails) {
  if (!vm) return [];
  const resource = protectionDetails.resources[vm.id];
  const differs = (record, reference) => record.sourceState !== "available"
    || record.configuredAssociation.status === "unknown"
    || record.capacityReservationGroupId !== reference.capacityReservationGroupId;
  return [
    ...resource.modelIds.ids.map((id) => protectionDetails.models[id])
      .filter((record) => differs(record, vm)).map((record) => ({ ...record, configurationLabel: "Backing VMSS" })),
    ...resource.instanceIds.ids.map((id) => protectionDetails.instances[id])
      .filter((record) => {
        const model = protectionDetails.models[record.modelId];
        return differs(record, model?.sourceState === "available" && model.configuredAssociation.status !== "unknown" ? model : vm);
      }).map((record) => ({ ...record, configurationLabel: "Instance" })),
  ];
}

function coverageConfigurationHeading(vm, records) {
  if (vm?.configuredAssociation.status === "unknown"
      || records.some((record) => record.sourceState !== "available" || record.configuredAssociation.status === "unknown")) {
    return "CRG configurations differ or are unavailable";
  }
  return vm?.resourceType === COVERAGE_RESOURCE_TYPES[2].value
    && records.some((record) => record.configurationLabel === "Backing VMSS")
    ? "Node pool and backing VMSS configurations differ" : "CRG configurations differ";
}

function createVmCoverageFeature() {
  return {
    vms: [],
    vmMetadata: null,
    protectionDetails: null,
    backingDetailsVm: null,
    backingDrawerGroups: [],
    backingConsumerPages: {},
    backingConsumersExpanded: {},
    backingZoneDisplayMode: "logical",
    _backingReturnFocus: null,
    vmsLoading: false,
    vmsLoaded: false,
    vmLoadDurationMs: null,
    vmLoadedAt: null,
    vmFilter: "",
    vmSort: { key: null, direction: null },
    zoneDisplayMode: "logical",
    selectedVmIds: {},
    odcrDetailsVm: null,
    odcrGroupOpen: { passed: false, failed: true, unknown: false },
    coverageReportGroupBy: "none",
    coverageFacetSelections: {},
    coverageUnmarkedOwner: "required",
    coverageReportEditingContext: null,
    coverageReportSorts: {
      details: { key: "count", direction: "desc" },
      coverage: { key: "percent", direction: "desc" },
      unassociation: { key: "percent", direction: "desc" },
      marking: { key: "marked", direction: "desc" },
      prerequisites: { key: "count", direction: "desc" },
      issues: { key: "count", direction: "desc" },
    },
    vmReportBaseRows: [],
    filteredVms: [],
    paginatedVms: [],
    coverageReportView: null,
    coverageCategoryCounts: {},
    coverageReportFocusRows: [],
    coverageDecisionTooltip: null,
    coverageCrgTooltip: null,
    vmPage: 1,
    vmPageSize: 20,
    vmPageCount: 1,
    vmFilters: [
      { key: "subscriptionId", label: "Subscription", searchable: true, showSelectAll: true, options: [], selected: [] },
      { key: "resourceGroup", label: "Resource group", searchable: true, showSelectAll: true, options: [], selected: [] },
      { key: "location", label: "Location", searchable: true, showSelectAll: true, options: [], selected: [] },
      { key: "deploymentType", label: "Deployment", clientOnly: true, searchable: false, showSelectAll: true, options: [], selected: [] },
      { key: "resourceType", label: "Resource type", clientOnly: true, searchable: false, showSelectAll: true,
        options: COVERAGE_RESOURCE_TYPES, selected: COVERAGE_RESOURCE_TYPES.map((type) => type.value) },
      { key: "vmSize", label: "VM size", searchable: true, showSelectAll: true, options: [], selected: [] },
      { key: "vmssFlexible", label: "VMSS Flexible", searchable: false, showSelectAll: true, options: [], selected: [] },
      { key: "protection", label: "Capacity backing", clientOnly: true, searchable: false, showSelectAll: true, options: [], selected: [] },
      { key: "odcrCoverageDecision", label: "ODCR coverage", clientOnly: true, searchable: false, showSelectAll: true,
        options: [{ value: "unmarked", label: "Unmarked" }, { value: "required", label: "Required" }, { value: "not_required", label: "Not required" }],
        selected: ["unmarked", "required", "not_required"] },
      { key: "odcrCoveragePriority", label: "ODCR priority", clientOnly: true, searchable: false, showSelectAll: true,
        options: [{ value: "low", label: "Low" }, { value: "medium", label: "Medium" }, { value: "high", label: "High" }],
        selected: ["low", "medium", "high"] },
    ],
    _vmRequests: createLatestRequest(),
    _coverageReportModel: null,
    _coverageReportMetadata: null,

    async loadVms(resetLocalSubscription = false) {
      const request = this._vmRequests.begin();
      const startedAt = performance.now();
      this.closeCopyMenu(false);
      this.backingDetailsVm = null;
      this._backingReturnFocus = null;
      this.backingDrawerGroups = [];
      this.vmsLoading = true;
      this.vmLoadDurationMs = null;
      this.selectedVmIds = {};
      this.vms = [];
      this.protectionDetails = null;
      try {
        const data = await requestJson("/api/odcr/coverage", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(this.globalScopeRequest()),
          signal: request.signal,
        });
        if (!this._vmRequests.isCurrent(request.id)) return;
        const prepared = prepareCoveragePrerequisites(data.value, data.metadata);
        const details = validateCoverageProtection(data);
        const freezeDetails = (value) => {
          if (value && typeof value === "object") {
            Object.values(value).forEach(freezeDetails);
            Object.freeze(value);
          }
          return value;
        };
        this.vmMetadata = prepared.metadata;
        this.vms = prepared.rows;
        this.protectionDetails = freezeDetails(details);
        this._coverageReportModel = null;
        this.syncVmBusinessContextFilters();
        if (!this.coverageReportGroupOptions.some((option) => option.key === this.coverageReportGroupBy)) {
          this.coverageReportGroupBy = "subscription";
        }
        this.seedVmFilterOptions(this.vms, resetLocalSubscription);
        this.rebuildVmView();
        this.vmsLoaded = true;
        this.vmLoadDurationMs = performance.now() - startedAt;
        this.vmLoadedAt = Date.now();
      } catch (err) {
        if (err && err.name === "AbortError" || !this._vmRequests.isCurrent(request.id)) return;
        this.vms = [];
        this.filteredVms = [];
        this.paginatedVms = [];
        this.coverageReportView = null;
        this.vmsLoaded = false;
        this.notify(`Failed to load resources: ${err.message || err}`);
      } finally {
        if (this._vmRequests.isCurrent(request.id)) this.vmsLoading = false;
        this._vmRequests.finish(request.id);
      }
    },

    seedVmFilterOptions(rows, resetLocalSubscription = false) {
      seedResourceTableFilterOptions(this.vmFilters, this.vmMetadata, rows, resetLocalSubscription);
      this.seedDeploymentFilterOptions(rows);
      setTableFilterOptions(this.vmFilters, "vmSize", distinctTableOptions(rows, "vmSize"));
      setTableFilterOptions(this.vmFilters, "vmssFlexible", [false, true]
        .map((value) => ({ value, label: value ? "Yes" : "No" })));
      setTableFilterOptions(this.vmFilters, "protection", COVERAGE_BACKING_STATUSES
        .filter((status) => rows.some((row) => row.protection.status === status.value)));
    },

    get vmBusinessContextFields() {
      return businessContextFields(this.vmMetadata);
    },

    syncVmBusinessContextFilters() {
      this.vmFilters = syncBusinessContextFilters(this.vmFilters, this.vmMetadata);
    },

    vmBusinessContextFilterKey(fieldKey) {
      return businessContextFilterKey(fieldKey);
    },

    vmBusinessContextValue(vm, fieldKey) {
      return businessContextValue(vm, fieldKey);
    },

    vmBusinessContextDisplay(vm, fieldKey) {
      return businessContextDisplay(vm, fieldKey);
    },

    seedDeploymentFilterOptions(rows) {
      const filter = this.vmFilters.find((item) => item.key === "deploymentType");
      filter.options = [...new Set(rows.flatMap((vm) => coverageDeploymentValues(vm, this.zoneDisplayMode)))]
        .map((value) => ({
          value,
          label: value === "Regional" ? value : `${this.zoneDisplayPrefix} ${value}`,
        })).sort((left, right) => {
        if (left.value === "Regional") return -1;
        if (right.value === "Regional") return 1;
        return left.value.localeCompare(right.value, undefined, { numeric: true });
      });
      filter.selected = filter.options.map((option) => option.value);
    },

    get zoneDisplayPrefix() {
      return this.zoneDisplayMode === "physical" ? "Phy" : "Log";
    },

    deploymentFilterValue(vm) {
      return coverageDeploymentValues(vm, this.zoneDisplayMode).join(", ");
    },

    deploymentDisplay(vm) {
      const values = coverageDeploymentValues(vm, this.zoneDisplayMode);
      if (!values[0].startsWith("Zone ")) return values[0];
      return `${this.zoneDisplayPrefix} Zone ${values.map((value) => value.slice(5)).join(", ")}`;
    },

    toggleZoneDisplay() {
      const filterGroups = [this.vmFilters, this.odcrUsageFilters];
      if (Array.isArray(this.allocationVmFilters)) filterGroups.push(this.allocationVmFilters);
      for (const filters of filterGroups) {
        const filter = filters.find((item) => item.key === "deploymentType");
        filter.selected = filter.options.map((option) => option.value);
      }
      this.zoneDisplayMode = this.zoneDisplayMode === "logical" ? "physical" : "logical";
      this.selectedVmIds = {};
      this.seedDeploymentFilterOptions(this.vms);
      this.rebuildVmView();
      this.seedOdcrUsageDeploymentFilterOptions(this.odcrUsageRows);
      this.rebuildOdcrUsageView();
      if (typeof this.seedAllocationVmDeploymentFilterOptions === "function") {
        this.seedAllocationVmDeploymentFilterOptions();
        this.rebuildAllocationVmView();
      }
    },

    get hasActiveVmFilters() {
      return this.vmFilters.some((filter) =>
        filter.options.length > 0 && filter.selected.length !== filter.options.length
      );
    },

    get hasActiveLocalVmFilters() {
      return this.hasActiveVmFilters
        || this.vmFilter.trim().length > 0;
    },

    rebuildVmView(resetPage = true) {
      const filterFields = {
        resourceType: "resourceType",
        subscriptionId: "subscriptionId",
        resourceGroup: "resourceGroup",
        location: "location",
        deploymentType: "deploymentType",
        vmSize: "vmSize",
        vmssFlexible: "isVmssFlexible",
      };
      const baseRows = filterTableRows(this.vms, this.vmFilters, (vm, filter) => {
        if (filter.key === "odcrCoverageDecision") {
          return filter.selected.includes((vm.odcrCoverage && vm.odcrCoverage.decision) || "unmarked");
        }
        if (filter.key === "odcrCoveragePriority") {
          return filter.selected.includes(vm.odcrCoverage && vm.odcrCoverage.priority);
        }
        if (filter.businessContextKey) {
          return matchesBusinessContextFilter(filter, vm);
        }
        if (filter.key === "deploymentType") {
          return coverageDeploymentValues(vm, this.zoneDisplayMode).some((value) => filter.selected.includes(value));
        }
        if (filter.key === "vmssFlexible") {
          return filter.selected.includes(vm.typeDetails?.isVmssFlexible);
        }
        if (filter.key === "protection") return filter.selected.includes(coverageBackingStatus(vm).value);
        const value = filter.key === "deploymentType"
          ? this.deploymentFilterValue(vm)
          : vm[filterFields[filter.key]];
        return filter.selected.includes(value);
      });
      this.vmReportBaseRows = searchTableRows(baseRows, this.vmFilter, (vm) => [
          coverageResourceName(vm), coverageResourceTypeLabel(vm), vm.resourceType, vm.subscriptionName, vm.subscriptionId,
          ...this.vmBusinessContextFields.map((field) => this.vmBusinessContextValue(vm, field.key)),
          vm.resourceGroup, vm.location, vm.locationDisplayName,
          this.deploymentDisplay(vm), vm.vmSize, vm.capacityReservationGroupName,
          ...coverageDeploymentValues(vm, this.zoneDisplayMode).map((value) =>
            value.startsWith("Zone ") ? `${this.zoneDisplayPrefix} ${value}` : value
          ),
          coverageBackingStatus(vm).label,
          this.odcrCoverageText(vm), vm.odcrCoverage && vm.odcrCoverage.note,
        ]);

      this.syncCoverageReportModel();

      const tableRows = [...this.coverageReportFocusRows];

      sortTableRows(tableRows, this.vmSort, (row, key) =>
        key === "odcrCoverage" ? this.odcrCoverageSortValue(row)
          : key === "name" ? coverageResourceName(row)
          : key === "deploymentType" ? this.deploymentFilterValue(row)
            : key === "isVmssFlexible" ? row.typeDetails?.isVmssFlexible
            : key === "protection" ? COVERAGE_BACKING_STATUSES.findIndex((status) => status.value === row.protection.status)
            : key.startsWith("businessContext:")
              ? this.vmBusinessContextValue(row, key.slice("businessContext:".length))
            : row[key]
      );
      this.filteredVms = tableRows;
      this.vmPageCount = Math.max(1, Math.ceil(tableRows.length / this.vmPageSize));
      this.vmPage = resetPage ? 1 : Math.min(this.vmPage, this.vmPageCount);
      this.updateVmPage();
      this.scheduleCoverageReportCharts();
    },

    syncCoverageReportModel() {
      if (!this._coverageReportModel || this._coverageReportMetadata !== this.vmMetadata) {
        this._coverageReportMetadata = this.vmMetadata;
        this._coverageReportModel = createReportModel({
          grouping: this.coverageReportGroupBy,
          facetMatchers: createCoverageReportFacetMatchers({
            groupDescriptor: (vm) => this.coverageReportGroupDescriptor(vm),
            metadata: this.vmMetadata,
          }),
        });
      }
      this._coverageReportModel.setGrouping(this.coverageReportGroupBy);
      this._coverageReportModel.setReferencePopulation(this.vmReportBaseRows);
      this._coverageReportModel.clearSelections();
      const actions = [];
      for (const [facet, values] of Object.entries(this.coverageFacetSelections)) {
        if (!values.length) continue;
        actions.push({
          facet,
          operation: "replace",
          values,
        });
      }
      if (actions.length > 0) this._coverageReportModel.applySelection(actions);
      const snapshot = this._coverageReportModel.getSnapshot();
      this.coverageReportFocusRows = [...snapshot.focusRecords];
      const populationFor = (visual) => this._coverageReportModel.getPopulationExcluding(
        this.coverageReportEditingContext?.visual === visual
          ? this.coverageReportEditingContext.facets
          : []
      );
      const requiredPopulationFor = (visual) => coverageReportBlockPopulation(
        populationFor(visual), "required", this.coverageUnmarkedOwner
      );
      const notRequiredPopulationFor = (visual) => coverageReportBlockPopulation(
        populationFor(visual), "not_required", this.coverageUnmarkedOwner
      );
      const visualPopulations = {
        coverage: requiredPopulationFor("coverage"),
        unassociation: notRequiredPopulationFor("unassociation"),
        marking: populationFor("marking"),
        coverageDetails: requiredPopulationFor("details"),
        prerequisites: requiredPopulationFor("prerequisites"),
        prerequisiteIssues: requiredPopulationFor("issues"),
      };
      this.coverageReportView = buildCoverageReportViewModel({
        referenceRows: snapshot.referenceRecords,
        focusRows: snapshot.focusRecords,
        visualPopulations,
        metadata: this.vmMetadata,
        groupBy: this.coverageReportGroupBy,
        groupDescriptor: (vm) => this.coverageReportGroupDescriptor(vm),
      });
      const categoryPopulation = this._coverageReportModel.getPopulationExcluding("coverageCategory");
      this.coverageCategoryCounts = Object.fromEntries(
        this.coverageCategoryValues.map((value) => [
          value,
          categoryPopulation.filter((row) => coverageReportCategoryKey(row) === value).length,
        ])
      );
    },

    get coverageRequiredCategoryValues() {
      return coverageReportCategoryValues(this.coverageUnmarkedOwner).required;
    },

    get coverageNotRequiredCategoryValues() {
      return coverageReportCategoryValues(this.coverageUnmarkedOwner).notRequired;
    },

    get coverageCategoryValues() {
      return [...this.coverageRequiredCategoryValues, ...this.coverageNotRequiredCategoryValues];
    },

    coverageCategoryCount(value) {
      return this.coverageCategoryCounts[value] || 0;
    },

    moveCoverageUnmarked(owner) {
      if (!["required", "not_required"].includes(owner) || owner === this.coverageUnmarkedOwner) return;
      this.coverageUnmarkedOwner = owner;
      if (typeof this.persistCoverageUnmarkedOwner === "function") this.persistCoverageUnmarkedOwner(owner);
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    get hasCoverageReportSelections() {
      return Object.values(this.coverageFacetSelections).some((values) => values.length > 0);
    },

    get coverageActiveFiltersText() {
      const facetLabels = {
        coverageCategory: "Coverage Category",
        marking: "Coverage Decision Status",
        association: "ODCR Association",
        protection: "Capacity Backing",
        prerequisiteStatus: "Prerequisite Status",
        prerequisiteIssue: "Prerequisite Issue",
      };
      const labels = Object.entries(this.coverageFacetSelections)
        .filter(([, values]) => values.length > 0)
        .map(([facet]) => facet === "dimension" ? this.coverageReportGroupLabel : facetLabels[facet])
        .filter(Boolean);
      if (labels.length === 0) return "";
      if (labels.length === 1) return `Active filters: ${labels[0]}`;
      return `Active filters: ${labels.slice(0, -1).join(", ")} and ${labels.at(-1)}`;
    },

    coverageFacetSelected(facet, value) {
      return (this.coverageFacetSelections[facet] || []).includes(value);
    },

    setCoverageFacet(visual, facet, value, event = null) {
      const current = this.coverageFacetSelections[facet] || [];
      const additive = Boolean(event && (event.ctrlKey || event.metaKey));
      const selected = current.includes(value);
      if (facet === "dimension" && selected && !additive) {
        this.coverageFacetSelections = { dimension: [value] };
        this.coverageReportEditingContext = { visual, facets: [facet] };
        this.selectedVmIds = {};
        this.rebuildVmView();
        return;
      }
      let next;
      if (additive) {
        next = selected
          ? current.filter((item) => item !== value)
          : [...current, value];
      } else {
        next = selected ? [] : [value];
      }
      this.coverageFacetSelections = { ...this.coverageFacetSelections, [facet]: next };
      if (!(facet === "dimension" && additive && selected)) {
        this.coverageReportEditingContext = { visual, facets: [facet] };
      }
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    setCoverageFacetValues(visual, facet, values) {
      const current = this.coverageFacetSelections[facet] || [];
      const sameValues = current.length === values.length
        && values.every((value) => current.includes(value));
      this.coverageFacetSelections = {
        ...this.coverageFacetSelections,
        [facet]: sameValues ? [] : [...values],
      };
      this.coverageReportEditingContext = { visual, facets: [facet] };
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    clearCoverageReportSelections() {
      if (!this.hasCoverageReportSelections) return;
      this.coverageFacetSelections = {};
      this.coverageReportEditingContext = null;
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    visibleCoveragePrerequisiteRows() {
      return this.coverageSortedRows("prerequisites");
    },

    cycleCoverageReportSort(table, key) {
      const current = this.coverageReportSorts[table];
      const direction = current.key === key && current.direction === "desc" ? "asc" : "desc";
      this.coverageReportSorts = { ...this.coverageReportSorts, [table]: { key, direction } };
    },

    coverageReportSortIndicator(table, key) {
      const sort = this.coverageReportSorts[table];
      if (!sort || sort.key !== key) return "";
      return sort.direction === "asc" ? "↑" : "↓";
    },

    coverageSortedRows(table, sourceRows = null) {
      const rows = [...(sourceRows || {
        coverage: this.coverageReportView?.coverage?.rows,
        unassociation: this.coverageReportView?.unassociation?.rows,
        marking: this.coverageReportView?.marking?.rows,
        details: this.coverageReportView?.coverageDetails?.rows,
        prerequisites: this.coverageReportView?.prerequisites?.rows,
        issues: this.coverageReportView?.prerequisiteIssues?.rows,
      }[table] || [])];
      const sort = this.coverageReportSorts[table];
      const value = (row) => {
        if (sort.key === "label") return row.label;
        if (table === "coverage") return row.assignedPercent ?? -1;
        if (table === "unassociation") return row.unassociatedPercent ?? -1;
        if (table === "marking") return row.markedPercent ?? -1;
        if (table === "prerequisites") return row.unsupportedOrUnknownCount;
        return row.referenceCount;
      };
      const direction = sort.direction === "asc" ? 1 : -1;
      return rows.sort((left, right) => {
        const leftValue = value(left);
        const rightValue = value(right);
        const compared = typeof leftValue === "string"
          ? leftValue.localeCompare(rightValue, undefined, { sensitivity: "base", numeric: true })
          : leftValue - rightValue;
        const coverageCountDifference = table === "coverage" && sort.key === "percent"
          ? left.assignedReferenceCount - right.assignedReferenceCount
          : table === "unassociation" && sort.key === "percent"
            ? left.unassociatedReferenceCount - right.unassociatedReferenceCount
          : 0;
        return compared * direction
          || coverageCountDifference * direction
          || left.label.localeCompare(right.label);
      });
    },

    updateVmPage() {
      this.closeCopyMenu(false);
      this.paginatedVms = paginateTableRows(this.filteredVms, this.vmPage, this.vmPageSize);
    },

    setVmPage(page) {
      this.vmPage = Math.max(1, Math.min(page, this.vmPageCount));
      this.updateVmPage();
    },

    setVmPageSize(value) {
      const pageSize = Number(value);
      if (![20, 50, 100, 200].includes(pageSize)) return;
      this.vmPageSize = pageSize;
      this.vmPageCount = Math.max(1, Math.ceil(this.filteredVms.length / pageSize));
      this.vmPage = 1;
      this.updateVmPage();
    },

    vmPageStart() {
      return tablePageStart(this.filteredVms.length, this.vmPage, this.vmPageSize);
    },

    vmPageEnd() {
      return tablePageEnd(this.filteredVms.length, this.vmPage, this.vmPageSize);
    },

    vmLoadedSummaryText() {
      if (this.vmLoadDurationMs === null || this.vmLoadedAt === null) return "";
      return `${this.vms.length} resources ${this.vmLoadDurationText().toLowerCase()}, ${this.vmLoadedAgoText()}`;
    },

    exportVmsCsv() {
      this.filteredVms.forEach((row) => coverageReportPrerequisites(row, this.vmMetadata));
      const columns = [
        ["Name", (vm) => coverageResourceName(vm)],
        ["Resource type", (vm) => vm.resourceType],
        ["Resource ID", (vm) => vm.id],
        ["Cluster", (vm) => vm.typeDetails?.clusterName],
        ["Subscription", (vm) => vm.subscriptionName || vm.subscriptionId],
        ...this.vmBusinessContextFields.map((field) => [
          field.name,
          (vm) => this.vmBusinessContextValue(vm, field.key),
        ]),
        ["Subscription ID", (vm) => vm.subscriptionId],
        ["Resource group", (vm) => vm.resourceGroup],
        ["Region", (vm) => locationDisplay(vm)],
        ["Deployment", (vm) => this.deploymentDisplay(vm)],
        ["VM size", (vm) => vm.vmSize],
        ["ODCR coverage", (vm) => this.odcrCoverageText(vm)],
        ["Prerequisite status", (vm) => coverageReportPrerequisites(vm, this.vmMetadata).status ?? "Not implemented"],
        ["Capacity reservation group", (vm) => vm.capacityReservationGroupName],
        ["Capacity backing status", (vm) => coverageBackingStatus(vm).label],
        ["Capacity backing reason", (vm) => vm.protection.reason],
        ["Current instances", (vm) => vm.protection.currentInstanceCount],
        ["Backed instances", (vm) => vm.protection.backedInstanceCount],
        ["Matching reservation names", (vm) => this.matchingReservations(vm).map((record) => record.name || "").join(";")],
        ["Matching reservation IDs", (vm) => this.matchingReservations(vm).map((record) => record.id).join(";")],
        ["VMSS Flexible", (vm) => this.vmFlexibleText(vm)],
      ];
      downloadCsv(
        `azure-capacity-resources-${new Date().toISOString().slice(0, 10)}.csv`,
        columns,
        this.filteredVms,
      );
    },

    onVmSearchInput(value) {
      this.vmFilter = value;
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    get coverageReportGroupOptions() {
      return [
        { key: "none", label: "None" },
        { key: "subscription", label: "Subscription" },
        { key: "location", label: "Location" },
        ...this.vmBusinessContextFields.map((field) => ({
          key: this.vmBusinessContextFilterKey(field.key),
          label: field.name,
        })),
      ];
    },

    get coverageReportGroupLabel() {
      return this.coverageReportGroupOptions.find((option) => option.key === this.coverageReportGroupBy)?.label
        || "Dimension";
    },

    coverageReportTitle(baseTitle) {
      return this.coverageReportGroupBy === "none"
        ? baseTitle
        : `${baseTitle} by ${this.coverageReportGroupLabel}`;
    },

    setCoverageReportGroupBy(groupBy) {
      if (!this.coverageReportGroupOptions.some((option) => option.key === groupBy)) return;
      this.coverageReportGroupBy = groupBy;
      this.coverageFacetSelections = {};
      this.coverageReportEditingContext = null;
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    coverageReportGroupDescriptor(vm) {
      if (this.coverageReportGroupBy === "subscription") {
        const value = String(vm.subscriptionId || "").trim();
        return {
          key: value ? `subscription:${value.toLowerCase()}` : BUSINESS_CONTEXT_NOT_MAPPED,
          label: vm.subscriptionName || value || "Not mapped",
          missing: !value,
        };
      }
      if (this.coverageReportGroupBy === "location") {
        const value = String(vm.location || "").trim();
        return {
          key: value ? `location:${value.toLocaleLowerCase()}` : BUSINESS_CONTEXT_NOT_MAPPED,
          label: locationDisplay(vm) || "Not mapped",
          missing: !value,
        };
      }
      const fieldKey = this.coverageReportGroupBy.slice("businessContext:".length);
      const value = this.vmBusinessContextValue(vm, fieldKey);
      return {
        key: value === null ? BUSINESS_CONTEXT_NOT_MAPPED : `context:${value.toLocaleLowerCase()}`,
        label: value ?? "Not mapped",
        missing: value === null,
      };
    },

    onVmFilterChange() {
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    resetLocalVmFilters() {
      this.vmFilter = "";
      for (const filter of this.vmFilters) {
        filter.selected = filter.options.map((option) => option.value);
      }
      this.selectedVmIds = {};
      this.rebuildVmView();
    },

    vmSelectionKey(vm) {
      return String(vm && vm.id || "").toLowerCase();
    },

    isVmSelected(vm) {
      return this.selectedVmIds[this.vmSelectionKey(vm)] === true;
    },

    setVmSelected(vm, selected) {
      const key = this.vmSelectionKey(vm);
      if (!key) return;
      const next = { ...this.selectedVmIds };
      if (selected) next[key] = true;
      else delete next[key];
      this.selectedVmIds = next;
    },

    toggleVmSelection(vm) {
      this.setVmSelected(vm, !this.isVmSelected(vm));
    },

    get selectedVmCount() {
      return Object.keys(this.selectedVmIds).length;
    },

    get allVisibleVmsSelected() {
      return this.paginatedVms.length > 0 && this.paginatedVms.every((vm) => this.isVmSelected(vm));
    },

    get someVisibleVmsSelected() {
      return !this.allVisibleVmsSelected && this.paginatedVms.some((vm) => this.isVmSelected(vm));
    },

    setAllVisibleVmsSelected(selected) {
      const next = { ...this.selectedVmIds };
      for (const vm of this.paginatedVms) {
        const key = this.vmSelectionKey(vm);
        if (!key) continue;
        if (selected) next[key] = true;
        else delete next[key];
      }
      this.selectedVmIds = next;
    },

    cycleVmSort(key) {
      this.vmSort = nextTableSort(this.vmSort, key);
      this.rebuildVmView();
    },

    vmSortIndicator(key) {
      if (this.vmSort.key !== key) return "";
      return this.vmSort.direction === "asc" ? "↑" : "↓";
    },

    backingLabel(vm) { return coverageBackingStatus(vm).label; },
    backingClass(vm) { return coverageBackingStatus(vm).tone; },
    backingFraction(vm) {
      return vm.resourceType !== COVERAGE_RESOURCE_TYPES[0].value
        && !["unknown", "no_current_instances"].includes(vm.protection.status)
        ? `At least ${vm.protection.backedInstanceCount}/${vm.protection.currentInstanceCount}` : "";
    },

    prerequisiteStatusClass(status) {
      if (status === "Supported") return "ok";
      if (status === "Unsupported") return "err";
      if (status === "Unknown") return "warn";
      return "muted";
    },

    coverageDecisionAuditName(vm) {
      const updatedBy = vm && vm.odcrCoverage && vm.odcrCoverage.updatedBy;
      return updatedBy && (updatedBy.displayName || updatedBy.objectId) || "Unknown editor";
    },

    coverageDecisionHasAudit(vm) {
      const coverage = vm && vm.odcrCoverage;
      return Boolean(coverage && coverage.updatedAt);
    },

    coverageTooltipPosition(element, height = 150) {
      const rect = element.getBoundingClientRect();
      const width = Math.min(390, window.innerWidth - 24);
      const left = Math.max(12, Math.min(rect.left, window.innerWidth - width - 12));
      const showAbove = rect.bottom + height + 8 > window.innerHeight - 12;
      return {
        left,
        top: showAbove ? Math.max(height + 12, rect.top - 8) : rect.bottom + 8,
        showAbove,
      };
    },

    showCoverageDecisionTooltip(vm, element) {
      this.coverageDecisionTooltip = { vm, ...this.coverageTooltipPosition(element) };
    },

    hideCoverageDecisionTooltip() {
      this.coverageDecisionTooltip = null;
    },

    showCoverageCrgTooltip(vm, element) {
      const text = this.coverageCrgWarning(vm);
      this.coverageCrgTooltip = text
        ? { resourceId: vm.id, anchor: element, text, ...this.coverageTooltipPosition(element) }
        : null;
      if (!text) return;
      this.$nextTick(() => this.positionCoverageCrgTooltip());
    },

    positionCoverageCrgTooltip() {
      const tooltip = this.coverageCrgTooltip;
      const element = this.$refs.coverageCrgTooltip;
      if (!tooltip || !element) return;
      const rect = tooltip.anchor.getBoundingClientRect();
      if (rect.bottom < 0 || rect.top > window.innerHeight || rect.right < 0 || rect.left > window.innerWidth) {
        this.hideCoverageCrgTooltip();
        return;
      }
      Object.assign(tooltip, this.coverageTooltipPosition(tooltip.anchor, element.getBoundingClientRect().height));
    },

    hideCoverageCrgTooltip() {
      this.coverageCrgTooltip = null;
    },

    hasOdcrDetails(vm) {
      return coverageReportPrerequisites(vm, this.vmMetadata).requirements !== null;
    },

    openOdcrDetails(vm) {
      if (this.hasOdcrDetails(vm)) {
        const { requirements } = coverageReportPrerequisites(vm, this.vmMetadata);
        this.odcrDetailsVm = {
          ...vm,
          odcrRequirements: requirements,
        };
        const hasFailures = requirements.some((result) => result.status === "Failed");
        const hasUnknown = requirements.some((result) => result.status === "Unknown");
        this.odcrGroupOpen = { passed: !hasFailures && !hasUnknown, failed: hasFailures, unknown: !hasFailures && hasUnknown };
      }
    },

    odcrRequirementDefinition(code) {
      const metadata = this.vmMetadata && this.vmMetadata.odcrRequirements;
      return ((metadata && metadata.definitions) || []).find((item) => item.key === code) || {};
    },

    closeOdcrDetails() {
      this.odcrDetailsVm = null;
    },

    odcrCoverageText(vm) {
      const coverage = vm && vm.odcrCoverage;
      if (!coverage || !coverage.decision) return "Unmarked";
      if (coverage.decision === "not_required") return "Not required";
      const priority = coverage.priority
        ? coverage.priority.charAt(0).toUpperCase() + coverage.priority.slice(1)
        : "";
      return `Required${priority ? ` · ${priority}` : ""}`;
    },

    odcrCoverageClass(vm) {
      const coverage = vm && vm.odcrCoverage;
      if (!coverage || !coverage.decision) return "muted";
      if (coverage.decision === "not_required") return "ok";
      return coverage.priority === "high" ? "err" : coverage.priority === "medium" ? "warn" : "running";
    },

    odcrCoverageSortValue(vm) {
      const coverage = vm && vm.odcrCoverage;
      if (!coverage || !coverage.decision) return "0-unmarked";
      if (coverage.decision === "not_required") return "1-not-required";
      const rank = { low: "1", medium: "2", high: "3" }[coverage.priority] || "0";
      return `2-required-${rank}`;
    },

    odcrRequirementClass(status) {
      switch (status) {
        case "Passed": return "ok";
        case "Failed": return "err";
        case "Unknown": return "warn";
        default: return "muted";
      }
    },

    odcrRequirementIcon(status) {
      if (status === "Failed") return "failed";
      if (status === "Unknown") return "unknown";
      return "passed";
    },

    showOdcrRequirementReason(requirement) {
      return Boolean(requirement.reason || requirement.observedValue != null || requirement.resourceId);
    },

    odcrRequirementGroups() {
      if (!this.odcrDetailsVm) return [];
      const requirements = this.odcrDetailsVm.odcrRequirements;
      const passed = requirements.filter((item) => item.status === "Passed");
      const failed = requirements.filter((item) => item.status === "Failed");
      const unknown = requirements.filter((item) => item.status === "Unknown");
      return [
        { key: "passed", label: `Passed (${passed.length}/${requirements.length})`, items: passed },
        { key: "failed", label: `Failed (${failed.length}/${requirements.length})`, items: failed },
        { key: "unknown", label: `Unknown (${unknown.length}/${requirements.length})`, items: unknown },
      ];
    },

    toggleOdcrGroup(key) {
      this.odcrGroupOpen[key] = !this.odcrGroupOpen[key];
    },

    coverageResourceName,
    coverageResourceTypeLabel,
    coverageCrgWarning(vm) { return coverageCrgWarning(vm, this.protectionDetails); },

    matchingReservations(vm) {
      const resource = this.protectionDetails?.resources[vm.id];
      if (!resource) throw new Error("ODCR protection contract error: missing resource details");
      return resource.matchingReservationIds.ids.map((id) => this.protectionDetails.capacityReservations[id]);
    },

    evidenceCount(evidence) {
      return evidence.state === "complete" ? String(evidence.ids.length)
        : evidence.state === "unavailable" ? "Unavailable"
          : `${evidence.state === "invalid" ? "Invalid" : "Incomplete"} (${evidence.ids.length} known)`;
    },

    backingConsumer(id, reservation = null) {
      const instance = this.protectionDetails.instances[id];
      const owner = instance?.ownerResourceId;
      const parent = this.vms.find((vm) => vm.id === owner && vm.resourceType !== COVERAGE_RESOURCE_TYPES[0].value);
      const allocated = reservation?.allocatedInstanceIds;
      const vmssInstance = id.match(/\/virtualmachinescalesets\/([^/]+)\/virtualmachines\/([^/]+)$/i);
      const inferredName = vmssInstance ? `${vmssInstance[1]} / ${vmssInstance[2]}` : id.split("/").at(-1);
      return {
        id, name: instance?.name || inferredName, parent,
        ownershipUnknown: !instance && Boolean(vmssInstance),
        inventoryWarning: instance ? "" : "This instance is associated with this reservation but is not in the collected app inventory. Its name is derived from the resource ID; additional ownership details are unknown.",
        model: this.protectionDetails.models[instance?.modelId],
        allocation: !reservation ? "" : allocated.ids.includes(id) ? "Allocated"
          : allocated.state === "complete" ? "Not allocated" : "Allocation unavailable",
      };
    },

    backingCopyItems(record, model = null) {
      const pool = record.resourceType === COVERAGE_RESOURCE_TYPES[2].value;
      const items = resourceCopyItems(record, pool ? "pool" : "resource");
      if (pool && model) items.push(...resourceCopyItems(model, "VMSS"));
      return items;
    },

    openBackingCopyMenu(record, trigger, model = null) {
      this.openCopyMenu(this.backingCopyItems(record, model), trigger);
    },

    backingLocationDisplay(record) {
      return locationDisplay(record.locationDisplayName ? record
        : this.vms.find((row) => row.location === record.location && row.locationDisplayName) || record);
    },

    backingDeploymentDisplay(record) {
      if (this.backingZoneDisplayMode === "physical" && record.logicalZones?.length
          && (!Array.isArray(record.physicalZones)
            || record.physicalZones.length !== record.logicalZones.length
            || record.physicalZones.some((zone) => typeof zone !== "string" || !zone.trim()))) {
        return "Unresolved";
      }
      const values = coverageDeploymentValues(record, this.backingZoneDisplayMode);
      return values[0].startsWith("Zone ")
        ? `${this.backingZoneDisplayMode === "physical" ? "Phy" : "Log"} ${values.join(", ")}`
        : values.join(", ");
    },

    backingGroupName(id) {
      return id ? this.protectionDetails.capacityReservationGroups[id].name || id : "None";
    },

    backingConfigurationDifferences() {
      return coverageConfigurationDifferences(this.backingDetailsVm, this.protectionDetails);
    },

    backingConfigurationHeading() {
      return coverageConfigurationHeading(this.backingDetailsVm, this.backingConfigurationDifferences());
    },

    backingResourceIssues() {
      const vm = this.backingDetailsVm;
      if (!vm) return [];
      const resource = this.protectionDetails.resources[vm.id];
      const represented = new Set(this.backingConfigurationDifferences().map((record) => record.id));
      for (const id of resource.instanceIds.ids) {
        const instance = this.protectionDetails.instances[id];
        const model = this.protectionDetails.models[instance.modelId];
        if (model && represented.has(model.id) && instance.sourceState === "available"
            && instance.configuredAssociation.status !== "unknown"
            && instance.capacityReservationGroupId === model.capacityReservationGroupId) represented.add(id);
      }
      return resource.issues.filter((issue) =>
        !["configuration_difference", "model_configuration_difference"].includes(issue.code)
        || !issue.relatedIds.some((id) => represented.has(id)));
    },

    backingModelDiagnostics() {
      if (!this.backingDetailsVm) return [];
      return this.protectionDetails.resources[this.backingDetailsVm.id].modelIds.ids
        .map((id) => this.protectionDetails.models[id]).filter((record) => record.issues.length);
    },

    backingReservationIssues(reservation) {
      return reservation.issues.filter((issue) => !(reservation.allocatedInstanceIds.state === "unavailable"
        && issue.field === "allocatedInstanceIds"
        && ["unavailable_collection", "allocation_unavailable"].includes(issue.code)));
    },

    backingUnresolvedReservations(group) {
      if (!this.backingDetailsVm) return [];
      const resource = this.protectionDetails.resources[this.backingDetailsVm.id];
      const related = new Set([this.backingDetailsVm.id, ...resource.modelIds.ids, ...resource.instanceIds.ids]);
      const referenced = new Set(resource.issues.flatMap((issue) => issue.relatedIds));
      const matchingUnavailable = resource.issues.some((issue) => issue.code === "matching_unavailable");
      return group.reservationIds.ids.filter((id) => !group.reservations.some((record) => record.id === id))
        .map((id) => this.protectionDetails.capacityReservations[id])
        .filter((record) => record.sourceState !== "available" || referenced.has(record.id)
          || record.issues.some((issue) => issue.relatedIds.some((id) => related.has(id)))
          || matchingUnavailable && record.issues.some((issue) =>
            ["vmSize", "location", "logicalZones", "physicalZones"].includes(issue.field)));
    },

    backingNextSteps() {
      const vm = this.backingDetailsVm;
      if (!vm || !["not_protected", "partially_protected"].includes(vm.protection.status)) return [];
      const resource = this.protectionDetails.resources[vm.id];
      const steps = [];
      const failed = (coverageReportPrerequisites(vm, this.vmMetadata).requirements || [])
        .filter((result) => result.status === "Failed");
      if (failed.length) steps.push({
        key: "prerequisites",
        text: "Fix prerequisite gaps: " + failed.map((result) => this.odcrRequirementDefinition(result.key).label).join("; ") + ".",
      });
      const differences = this.backingConfigurationDifferences();
      if (differences.some((record) => record.configurationLabel === "Backing VMSS"
          && record.sourceState === "available" && record.configuredAssociation.status !== "unknown")
          && vm.configuredAssociation.status !== "unknown") {
        steps.push({ key: "configuration", text: "Align resource and backing VMSS CRG configurations." });
      }
      if (resource.instanceIds.state !== "complete" || resource.matchingReservationIds.state !== "complete") return steps;
      const instances = resource.instanceIds.ids.map((id) => this.protectionDetails.instances[id]);
      const knownPlacement = (record) => record.sourceState === "available" && record.location && record.vmSize
        && Array.isArray(record.logicalZones) && record.logicalZones.length <= 1
        && record.logicalZones.every((zone) => typeof zone === "string" && zone.trim());
      if (vm.configuredAssociation.status === "not_configured" && instances.length
          && instances.every((record) => knownPlacement(record) && record.location === vm.location
            && record.subscriptionId === vm.subscriptionId && record.configuredAssociation.status === "not_configured")) {
        const zonal = instances.some((record) => record.logicalZones.length);
        const placements = [...new Set(instances.map((record) => this.backingDeploymentDisplay(record)))];
        if ((!zonal || instances.every((record) => record.logicalZones.length)) && !placements.includes("Unresolved")) {
          steps.push({ key: "association", text: `Assign this resource to a ${zonal ? "zonal" : "regional"} CRG in ${this.backingLocationDisplay(vm)}`
            + (zonal ? ` (${placements.join(", ")})` : "") + "." });
        }
      }
      for (const group of this.backingDrawerGroups) {
        if (group.sourceState !== "available" || group.reservationIds.state !== "complete") continue;
        for (const reservation of group.reservations) {
          const contribution = reservation.contribution;
          if (reservation.sourceState !== "available" || reservation.currentCapacityState !== "available"
              || reservation.associatedInstanceIds.state !== "complete"
              || reservation.additionalAllocatedIds.length
              || ![contribution.currentInstanceCount, contribution.otherAssociatedInstanceCount,
                contribution.backedInstanceCount, reservation.configuredCapacity].every(Number.isSafeInteger)
              || contribution.backedInstanceCount >= contribution.currentInstanceCount) continue;
          const target = contribution.currentInstanceCount + contribution.otherAssociatedInstanceCount;
          if (!Number.isSafeInteger(target) || target <= reservation.currentCapacity) continue;
          const increase = reservation.configuredCapacity < target;
          steps.push({
            key: reservation.id, record: reservation,
            text: increase ? "Increase configured capacity on" : "Check provisioning and reported capacity for",
            detail: increase ? `from ${reservation.configuredCapacity} to ${target} ${target === 1 ? "instance" : "instances"}.`
              : `${target} needed; ${reservation.currentCapacity} reported reserved.`,
          });
        }
      }
      if (resource.unmatchedInstanceIds.state !== "complete") return steps;
      const missing = new Map();
      for (const id of resource.unmatchedInstanceIds.ids) {
        const instance = this.protectionDetails.instances[id];
        const group = this.protectionDetails.capacityReservationGroups[instance.capacityReservationGroupId];
        if (!knownPlacement(instance) || instance.configuredAssociation.status !== "configured"
            || !group || group.sourceState !== "available" || group.reservationIds.state !== "complete"
            || group.subscriptionId !== instance.subscriptionId || group.location !== instance.location
            || !Array.isArray(group.logicalZones)
            || Boolean(group.logicalZones.length) !== Boolean(instance.logicalZones.length)
            || instance.logicalZones.some((zone) => !group.logicalZones.includes(zone))
            || this.backingDeploymentDisplay(instance) === "Unresolved") continue;
        const key = JSON.stringify([group.id, instance.vmSize, instance.location, instance.logicalZones]);
        if (!missing.has(key)) missing.set(key, { key, record: group, instance, count: 0 });
        missing.get(key).count++;
      }
      for (const item of missing.values()) steps.push({
        key: item.key, record: item.record,
        text: `Create a capacity reservation for ${item.count} ${item.count === 1 ? "instance" : "instances"} of ${item.instance.vmSize}`
          + ` in ${this.backingLocationDisplay(item.instance)}`
          + (item.record.logicalZones.length ? ` (${this.backingDeploymentDisplay(item.instance)})` : "") + " in",
      });
      return steps;
    },

    backingLooseInstanceLists() {
      if (!this.backingDetailsVm) return [];
      const resource = this.protectionDetails.resources[this.backingDetailsVm.id];
      const listed = new Set(this.backingDrawerGroups.flatMap((group) => group.reservations.flatMap((record) => record.own)));
      const unmatched = resource.unmatchedInstanceIds;
      const remaining = resource.instanceIds.ids.filter((id) => !listed.has(id) && !unmatched.ids.includes(id));
      return [
        { key: "unmatched", label: "Instances without matching reserved capacity", evidence: unmatched },
        { key: "current", label: "Other current instances", evidence: { state: resource.instanceIds.state, ids: remaining } },
      ].filter((list) => list.evidence.state !== "complete" || list.evidence.ids.length);
    },

    backingAssociatedCount(reservation, kind) {
      if (kind === "total") return this.evidenceCount(reservation.associatedInstanceIds);
      if (reservation.instanceInventoryState !== "complete") {
        return reservation.instanceInventoryState === "invalid" ? "Invalid" : "Unavailable";
      }
      return this.evidenceCount({ state: reservation.associatedInstanceIds.state, ids: reservation[kind] });
    },

    backingVisibleConsumers(ids, key) {
      return this.backingConsumersExpanded[key] ? ids : ids.slice(0, 10);
    },

    backingReservationConsumers(reservation) {
      const other = this.backingVisibleConsumers(reservation.other, reservation.id);
      return [
        ...reservation.own.map((id) => ({ id, isOwn: true })),
        ...other.map((id) => ({ id, isOwn: false })),
      ];
    },

    toggleBackingConsumers(key) {
      this.closeCopyMenu(false);
      this.backingConsumersExpanded = {
        ...this.backingConsumersExpanded, [key]: !this.backingConsumersExpanded[key],
      };
    },

    openBackingDetails(vm, trigger = null) {
      this.closeCopyMenu(false);
      const resource = this.protectionDetails?.resources[vm.id];
      if (!resource) throw new Error("ODCR protection contract error: missing resource details");
      const owned = new Set(resource.instanceIds.ids);
      const groups = new Map();
      for (const reservation of this.matchingReservations(vm)) {
        const groupId = reservation.capacityReservationGroupId;
        if (!groups.has(groupId)) groups.set(groupId, {
          ...this.protectionDetails.capacityReservationGroups[groupId], reservations: [],
        });
        const associated = new Set(reservation.associatedInstanceIds.ids);
        groups.get(groupId).reservations.push({
          ...reservation, contribution: resource.contributions[reservation.id],
          instanceInventoryState: resource.instanceIds.state,
          showAllocationContext: reservation.allocatedInstanceIds.state !== "complete"
            && !(reservation.allocatedInstanceIds.state === "unavailable" && reservation.associatedInstanceIds.ids.length),
          own: reservation.associatedInstanceIds.ids.filter((id) => owned.has(id)),
          other: reservation.associatedInstanceIds.ids.filter((id) => !owned.has(id)),
          additionalAllocatedIds: reservation.allocatedInstanceIds.ids.filter((id) => !associated.has(id)),
        });
      }
      const relatedGroupIds = [vm.capacityReservationGroupId,
        ...resource.instanceIds.ids.map((id) => this.protectionDetails.instances[id].capacityReservationGroupId),
        ...resource.modelIds.ids.map((id) => this.protectionDetails.models[id].capacityReservationGroupId)];
      for (const id of relatedGroupIds.filter(Boolean)) {
        if (!groups.has(id)) groups.set(id, {
          ...this.protectionDetails.capacityReservationGroups[id], reservations: [],
        });
      }
      this.backingDrawerGroups = [...groups.values()];
      this.backingConsumerPages = {};
      this.backingConsumersExpanded = {};
      this.backingZoneDisplayMode = this.zoneDisplayMode;
      this._backingReturnFocus = trigger;
      this.backingDetailsVm = vm;
      if (this.$nextTick) this.$nextTick(() => this.$refs.backingClose?.focus());
    },

    closeBackingDetails() {
      this.closeCopyMenu(false);
      this.backingDetailsVm = null;
      this.backingDrawerGroups = [];
      this._backingReturnFocus?.focus();
      this._backingReturnFocus = null;
    },

    backingDrawerKeydown(event) {
      if (this.copyMenuKeydown(event)) return;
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

    backingConsumersPage(ids, key) {
      const page = this.backingConsumerPages[key] || 1;
      return ids.slice((page - 1) * 25, page * 25);
    },

    changeBackingConsumersPage(key, change, count) {
      this.closeCopyMenu(false);
      const page = this.backingConsumerPages[key] || 1;
      this.backingConsumerPages = { ...this.backingConsumerPages,
        [key]: Math.max(1, Math.min(Math.ceil(count / 25), page + change)) };
    },

    vmFlexibleText(vm) {
      const value = vm.typeDetails?.isVmssFlexible;
      return value === true ? "Yes" : value === false ? "No" : "Not applicable";
    },

    vmLoadDurationText() {
      if (this.vmLoadDurationMs === null) return "";
      const seconds = this.vmLoadDurationMs / 1000;
      if (seconds < 1) return "Loaded in less than a second";
      if (seconds < 10) return `Loaded in ${seconds.toFixed(1)} seconds`;
      if (seconds < 60) return `Loaded in ${Math.round(seconds)} seconds`;
      const minutes = Math.floor(seconds / 60);
      const remainingSeconds = Math.round(seconds % 60);
      return `Loaded in ${minutes} minute${minutes === 1 ? "" : "s"}${remainingSeconds ? ` ${remainingSeconds} seconds` : ""}`;
    },

    vmLoadedAgoText() {
      if (this.vmLoadedAt === null) return "";
      return this.relativeTimeText(this.vmLoadedAt);
    },
  };
}
