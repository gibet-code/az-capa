function createDataCollectionFeature() {
  return {
    statuses: { cr_usage: null, cost_details: null, cost_details_projection: null, price_sheet: null, price_sheet_projection: null, vm_meters: null, activity_log: null, zone_mapping: null, compute_skus: null, subscription_reference: null, location_reference: null, subscription_context: null },
    statusLoading: { cr_usage: false, cost_details: false, cost_details_projection: false, price_sheet: false, price_sheet_projection: false, vm_meters: false, activity_log: false, zone_mapping: false, compute_skus: false, subscription_reference: false, location_reference: false, subscription_context: false },
    dcPipelines: null,
    dcPipelinesLoading: false,
    dcPipelinesError: "",
    dcResetting: false,
    dcConfigOpen: false,
    dcConfigDraft: null,
    dcConfigError: "",
    dcConfigSaving: false,
    dcDetailsOpen: false,
    dcDetailsPipeline: null,
    dcDetailsRuns: [],
    dcDetailsLoading: false,
    dcDetailsError: "",
    dcDetailsContinuation: null,
    dcFlushOpen: false,
    dcFlush: null,
    _dcFlushOpener: null,
    _dcFlushKey: 0,
    collectionSections: [
      { kind: "cr_usage", title: "Capacity Reservation Usage", label: "Capacity Reservation Usage" },
      { kind: "cost_details", title: "Cost Details", label: "Cost Details" },
      { kind: "cost_details_projection", title: "Cost Details Projection", label: "Cost Details Projection" },
      { kind: "price_sheet", title: "Price Sheet", label: "Price Sheet" },
      { kind: "price_sheet_projection", title: "Price Sheet Projection", label: "Price Sheet Projection" },
      { kind: "vm_meters", title: "VM Meters", label: "VM Meters" },
      { kind: "activity_log", title: "Activity Log", label: "Activity Log" },
      { kind: "zone_mapping", title: "Zone Mapping", label: "Zone Mapping" },
      { kind: "compute_skus", title: "Compute SKU Properties", label: "Compute SKU Properties" },
      { kind: "subscription_reference", title: "Subscription Reference Data", label: "Subscription Reference Data", flushable: false },
      { kind: "location_reference", title: "Location Reference Data", label: "Location Reference Data", flushable: false },
      { kind: "subscription_context", title: "Business Context", label: "Business Context" },
    ],

    sectionTitle(kind) {
      const section = this.collectionSections.find((item) => item.kind === kind);
      return section ? section.title : (this.dcPipelines || []).find((row) => row.id === kind)?.name || kind;
    },

    get dcScheduleGroups() {
      const of = (kind) => {
        const rows = (this.dcPipelines || []).filter((row) => (row.kind === "maintenance") === (kind === "maintenance"));
        return rows.filter((row) => !row.dependsOn)
          .flatMap((row) => [row, ...rows.filter((other) => other.dependsOn === row.id)]);
      };
      return [
        { kind: "collection", title: "", column: "Pipeline", rows: of("collection") },
        { kind: "maintenance", title: "Maintenance", column: "Task", rows: of("maintenance") },
      ].filter((group) => group.rows.length);
    },

    // --- Flush panel: choose what to delete ---
    requestFlush(row) {
      if (row.supportsFlushTargets) return this.openFlush(row);
      return this.confirmFlush(row);
    },

    // `only` limits the panel to one top-level target.
    async openFlush(row, only = "") {
      if (!this.user.capabilities.administer) return;
      this._dcFlushOpener = document.activeElement;
      const flush = { key: ++this._dcFlushKey, id: row.id, name: row.name, only, targets: [], selected: {}, loading: true, error: "", busy: false };
      this.dcFlush = flush;
      this.dcFlushOpen = true;
      this.$nextTick(() => this.$refs.dcFlushClose?.focus());
      const current = () => this.dcFlushOpen && this.dcFlush.key === flush.key;
      try {
        const { targets } = await requestJson(`/api/data-collection/${row.id}/flush-targets`, {}, "stored data unavailable");
        if (current()) this.dcFlush.targets = only ? targets.filter((target) => target.id === only) : targets;
      } catch (error) {
        if (current()) this.dcFlush.error = error?.message || String(error);
      } finally {
        if (current()) this.dcFlush.loading = false;
      }
    },

    // Keep the draft set, as for the other drawers.
    closeFlush() {
      this.dcFlushOpen = false;
      this._dcFlushOpener?.focus?.();
    },

    dcFlushLeaves(targets) {
      return targets.flatMap((target) => (target.children?.length ? target.children : [target]));
    },

    // "all", "some" or "none" of the given targets.
    dcFlushState(targets) {
      const leaves = this.dcFlushLeaves(targets);
      const count = leaves.filter((leaf) => this.dcFlush.selected[leaf.id]).length;
      return count && count === leaves.length ? "all" : count ? "some" : "none";
    },

    dcFlushToggle(targets, selected) {
      for (const leaf of this.dcFlushLeaves(targets)) this.dcFlush.selected[leaf.id] = selected;
    },

    get dcFlushBytes() {
      return this.dcFlushLeaves(this.dcFlush?.targets || [])
        .filter((leaf) => this.dcFlush.selected[leaf.id]).reduce((total, leaf) => total + leaf.bytes, 0);
    },

    dcFlushSize(targets) {
      return formatStorageSize(targets.reduce((total, target) => total + target.bytes, 0));
    },

    // Only what the panel lists, even when all of it is selected: data can be collected meanwhile.
    dcFlushBody() {
      const { targets } = this.dcFlush;
      return { targets: targets.flatMap((target) => (this.dcFlushState([target]) === "all" ? [target.id]
        : (target.children || []).filter((child) => this.dcFlush.selected[child.id]).map((child) => child.id))) };
    },

    async submitFlush(everything = false) {
      const flush = this.dcFlush;
      if (!this.user.capabilities.administer || flush.busy || flush.loading) return;
      if (everything ? flush.only : this.dcFlushState(flush.targets) === "none") return;
      if (everything && !confirm(`Flush all collected data for ${flush.name}?`)) return;
      flush.busy = true;
      const started = await this.runOp(flush.id, "flush", everything ? {} : this.dcFlushBody());
      flush.busy = false;
      if (!started) return;
      // Another panel can have been opened meanwhile.
      if (this.dcFlushOpen && this.dcFlush.key === flush.key) this.closeFlush();
      this.notify(`${flush.name} flush started.`, "ok");
    },

    dcFlushKeydown(event) {
      if (!this.dcFlushOpen || event.defaultPrevented) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        this.closeFlush();
      } else if (event.key === "Tab") {
        const dialog = this.$refs.dcFlushDialog || event.currentTarget;
        const nodes = [...dialog.querySelectorAll("button:not([disabled]), input:not([disabled])")]
          .filter((node) => node.getClientRects().length);
        const edge = event.shiftKey ? nodes[0] : nodes[nodes.length - 1];
        if (document.activeElement === edge || !nodes.includes(document.activeElement)) {
          event.preventDefault();
          (event.shiftKey ? nodes[nodes.length - 1] : nodes[0])?.focus();
        }
      }
    },

    isRefreshBlocked(kind) {
      const status = this.statuses[kind];
      return !!(status && status.isRefreshEnabled === false);
    },

    async loadStatuses() {
      if (!this.user.capabilities.administer) return;
      for (const section of this.collectionSections) {
        await this.loadStatus(section.kind);
      }
    },

    // One cheap call feeds the schedule table (registry + config + run state only).
    async loadPipelines() {
      if (!this.user.capabilities.administer) return;
      this.dcPipelinesLoading = true;
      try {
        const data = await requestJson("/api/data-collection", {}, "schedule unavailable");
        this.dcPipelines = data.pipelines || [];
        this.dcPipelinesError = "";
      } catch (error) {
        this.dcPipelines = null;
        this.dcPipelinesError = error && error.message ? error.message : String(error);
      } finally {
        this.dcPipelinesLoading = false;
      }
    },

    // Clears every cadence/enablement override so the schedule reverts to code defaults.
    async resetPipelineDefaults() {
      if (!this.user.capabilities.administer) return;
      if (!confirm("Reset the data collection and maintenance schedules to defaults? All custom cadences and enablement changes will be discarded.")) return;
      this.dcResetting = true;
      try {
        await requestResponse("/api/data-collection/reset-defaults", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        await this.loadPipelines();
      } catch (error) {
        this.notify(`Reset to defaults failed: ${error && error.message ? error.message : error}`);
      } finally {
        this.dcResetting = false;
      }
    },
    // Frequency choices for the config drawer (scheduled cadences only — "Manual" is
    // expressed by disabling the pipeline, not by a zero frequency).
    dcFrequencyChoices(seconds) {
      const presets = [
        { value: 900, label: "15 minutes" },
        { value: 1800, label: "30 minutes" },
        { value: 3600, label: "1 hour" },
        { value: 21600, label: "6 hours" },
        { value: 43200, label: "12 hours" },
        { value: 86400, label: "1 day" },
        { value: 604800, label: "7 days" },
      ];
      if (seconds && !presets.some((choice) => choice.value === seconds)) {
        presets.push({ value: seconds, label: this.dcFrequencyLabel(seconds) });
        presets.sort((a, b) => a.value - b.value);
      }
      return presets;
    },

    dcFrequencyLabel(seconds) {
      if (!seconds) return "Manual";
      if (seconds % 86400 === 0) return `${seconds / 86400} day(s)`;
      if (seconds % 3600 === 0) return `${seconds / 3600} hour(s)`;
      if (seconds % 60 === 0) return `${seconds / 60} minute(s)`;
      return `${seconds}s`;
    },

    // A disabled pipeline runs on manual refresh only; an enabled one shows its cadence.
    dcFrequencyText(row) {
      if (!row.required) return "Not required";
      if (!row.enabled) return "Manual";
      const frequency = row.frequencySeconds ? this.dcFrequencyLabel(row.frequencySeconds) : "";
      if (row.dependsOn) return `After ${this.dcParentName(row.id)}${frequency && `, or every ${frequency}`}`;
      return frequency || "Manual";
    },

    // Name of the pipeline that starts this one when it ends, if any.
    dcParentName(id) {
      const rows = this.dcPipelines || [];
      const parent = rows.find((row) => row.id === id)?.dependsOn;
      return parent ? rows.find((row) => row.id === parent)?.name || parent : "";
    },

    dcTriggerText(run) {
      const parent = run.trigger === "dependency" && this.dcParentName(this.dcDetailsPipeline?.id);
      return parent ? `After ${parent}` : run.trigger || "—";
    },

    collectorRequirementText(row) {
      if (row.required || row.requiredByFeatures === null) return "";
      if (!row.requiredByFeatures.length) return "No feature currently requires this collector";
      return `Requires an enabled feature: ${row.requiredByFeatures.join(" or ")}`;
    },

    // True when an enabled pipeline's next scheduled run is now overdue.
    pipelineDue(row) {
      this._relativeTimeTick;
      if (!row || !row.enabled || !row.nextDueAt) return false;
      const t = new Date(row.nextDueAt).getTime();
      return !Number.isNaN(t) && t <= Date.now();
    },

    // Percent-complete from either progress shape: normalized {complete 0..1} (schedule
    // list / run-history) or raw {percentCompleted} (status / notifications).
    runningPercent(progress) {
      if (!progress) return null;
      if (typeof progress.complete === "number") return Math.round(progress.complete * 100);
      if (typeof progress.percentCompleted === "number") return Math.round(progress.percentCompleted);
      return null;
    },

    // One status-bullet contract shared by the schedule table, the details drawer, and
    // the notifications drawer. Running shows "Running - xx%" (spinner supplied by the
    // markup) with the custom-status label carried as the hover tooltip.
    collectorStatusDisplay(running, outcome, progress) {
      if (running) {
        const pct = this.runningPercent(progress);
        return {
          running: true,
          cls: "running",
          text: pct === null ? "Running" : `Running - ${pct}%`,
          title: progress?.label || "",
        };
      }
      const key = (outcome || "").toLowerCase();
      if (!key) return { running: false, cls: "muted", text: "—", title: "" };
      if (key === "completed") return { running: false, cls: "ok", text: "Completed", title: "" };
      if (key === "partial") return { running: false, cls: "warn", text: "Partial", title: "" };
      if (key === "no_work") return { running: false, cls: "muted", text: "No work", title: "" };
      return { running: false, cls: "err", text: key.charAt(0).toUpperCase() + key.slice(1), title: "" };
    },

    // --- Config edit drawer (enable/disable + cadence) ---
    openPipelineConfig(row) {
      if (!this.user.capabilities.administer) return;
      this.dcConfigDraft = {
        id: row.id,
        name: row.name,
        parentName: this.dcParentName(row.id),
        canDisable: row.canDisable,
        enabled: !!row.enabled,
        frequencySeconds: row.frequencySeconds || 86400,
        anchorSeconds: row.anchorSeconds || 0,
        revision: row.revision,
      };
      this.dcConfigError = "";
      this.dcConfigOpen = true;
    },

    closePipelineConfig() {
      // Keep the draft set; a null draft would make surviving drawer bindings
      // throw during Alpine's x-if teardown. openPipelineConfig() overwrites it.
      this.dcConfigOpen = false;
    },

    async savePipelineConfig() {
      if (!this.user.capabilities.administer || !this.dcConfigDraft) return;
      const draft = this.dcConfigDraft;
      this.dcConfigSaving = true;
      this.dcConfigError = "";
      try {
        await requestResponse(`/api/data-collection/${draft.id}/config`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            enabled: !!draft.enabled,
            frequencySeconds: Number(draft.frequencySeconds),
            anchorSeconds: Number(draft.anchorSeconds || 0),
            expectedRevision: draft.revision,
          }),
        });
        this.notify(`${draft.name} schedule updated.`, "ok");
        this.closePipelineConfig();
        await this.loadPipelines();
      } catch (error) {
        this.dcConfigError = error && error.message ? error.message : String(error);
      } finally {
        this.dcConfigSaving = false;
      }
    },

    // --- Details drawer (live status panel + run history) ---
    async openDetails(row) {
      if (!this.user.capabilities.administer) return;
      this.dcDetailsOpen = true;
      this.dcDetailsPipeline = { id: row.id, name: row.name, supportsFlush: row.supportsFlush, maintenance: row.kind === "maintenance" };
      this.dcDetailsRuns = [];
      this.dcDetailsContinuation = null;
      this.dcDetailsError = "";
      await this.refreshDetails();
    },

    closeDetails() {
      // Keep the pipeline set; a null pipeline would make surviving drawer
      // bindings throw during Alpine's x-if teardown. openDetails() overwrites it.
      this.dcDetailsOpen = false;
    },

    // The drawer's Refresh button reloads both the status panel and the run history.
    async refreshDetails() {
      if (!this.dcDetailsPipeline) return;
      this.dcDetailsRuns = [];
      this.dcDetailsContinuation = null;
      await Promise.all([
        this.loadStatus(this.dcDetailsPipeline.id),
        this.loadRunHistory(),
      ]);
    },

    get dcDetailsStatus() {
      return this.dcDetailsPipeline ? this.statuses[this.dcDetailsPipeline.id] : null;
    },

    // Live progress for a pipeline kind: prefer a running notification, else its status.
    progressForKind(kind) {
      const running = this.notifications.find((n) => n.kind === kind && n.isRunning && n.progress);
      if (running) return running.progress;
      const status = this.statuses[kind];
      return status && status.progress ? status.progress : null;
    },

    // Fetch one page of run history; passes the RowKey continuation to append the next.
    async loadRunHistory() {
      if (!this.dcDetailsPipeline) return;
      this.dcDetailsLoading = true;
      try {
        const params = new URLSearchParams({ limit: "50" });
        if (this.dcDetailsContinuation) params.set("after", this.dcDetailsContinuation);
        const data = await requestJson(
          `/api/data-collection/${this.dcDetailsPipeline.id}/run-history?${params}`,
          {},
          "run history unavailable",
        );
        this.dcDetailsRuns = [...this.dcDetailsRuns, ...(data.runs || [])];
        this.dcDetailsContinuation = data.nextContinuation || null;
        this.dcDetailsError = "";
      } catch (error) {
        this.dcDetailsError = error && error.message ? error.message : String(error);
      } finally {
        this.dcDetailsLoading = false;
      }
    },

    // Flush destroys collected data; require an explicit confirm before dispatching.
    confirmFlush(row) {
      if (!this.user.capabilities.administer) return;
      const next = row.id === "subscription_context"
        ? "the next scheduled run repopulates it, unless every enabled field uses a mapping file. In that case, run Refresh."
        : "the next run repopulates it.";
      if (!confirm(`Flush all collected data for ${row.name}? The schedule stays; ${next}`)) return;
      this.runOp(row.id, "flush");
    },

    dcRunSummaryText(run) {
      if (run.status === "running") {
        return run.progress?.label || "In progress";
      }
      if (!run.summary) return "—";
      if (this.dcDetailsPipeline?.maintenance && run.summary.message) return run.summary.message;
      if (Array.isArray(run.summary.outcomes)) {
        return [
          run.summary.status || run.status,
          ...run.summary.outcomes.map((outcome) =>
            [outcome.source, outcome.month, outcome.status, outcome.message].filter(Boolean).join(" — ")),
          ...(run.summary.cleanupFailed ? ["Cleanup failed"] :
            run.summary.cleanupPending ? ["Cleanup pending"] : []),
        ].filter(Boolean).join("; ");
      }
      if (typeof run.summary.publishedDataReady === "boolean") {
        return [
          run.summary.status || run.status,
          run.summary.message,
          run.summary.publishedDataReady ? "Published data ready" : "",
          run.summary.cleanupFailed ? "Cleanup failed" : run.summary.cleanupPending ? "Cleanup pending" : "",
        ].filter(Boolean).join("; ");
      }
      return Object.entries(run.summary)
        .map(([key, value]) => `${key}: ${value !== null && typeof value === "object" ? JSON.stringify(value) : value}`)
        .join(", ");
    },

    async loadStatus(kind) {
      if (!this.user.capabilities.administer) return;
      this.statusLoading[kind] = true;
      try {
        this.statuses[kind] = await requestJson(
          `/api/data-collection/${kind}/status`,
          {},
          "status unavailable",
        );
      } catch (error) {
        this.statuses[kind] = { error: error && error.message ? error.message : String(error) };
      } finally {
        this.statusLoading[kind] = false;
      }
    },

    refreshStatus(kind) {
      this.loadStatus(kind);
    },

    // Returns whether the operation started.
    async runOp(kind, operation, body = {}) {
      if (!this.user.capabilities.administer) return false;
      const title = this.sectionTitle(kind);
      try {
        await requestResponse(`/api/data-collection/${kind}/${operation}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      } catch (error) {
        const maintenance = (this.dcPipelines || []).some((row) => row.id === kind && row.kind === "maintenance");
        this.notify(`${title} ${maintenance ? "run" : operation} failed: ${error && error.message ? error.message : error}`);
        this.loadStatus(kind);
        return false;
      }
      await this.loadStatus(kind);
      setTimeout(() => {
        this.loadNotifications();
        this.loadPipelines();
        if (this.dcDetailsOpen && this.dcDetailsPipeline && this.dcDetailsPipeline.id === kind) {
          this.refreshDetails();
        }
      }, 800);
      return true;
    },
  };
}