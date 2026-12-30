function createBillingSourcesFeature() {
  return {
    billingSources: null,
    billingSourcesLoading: false,
    billingSourcesError: "",
    billingSourceBusy: "",
    billingSourceStarted: false,
    _billingSourcesRequest: 0,

    async loadBillingSources() {
      if (!this.user.capabilities.administer || this.billingSourceBusy) return;
      this.closeCopyMenu(false);
      const request = ++this._billingSourcesRequest;
      this.billingSourcesLoading = true;
      this.billingSourcesError = "";
      try {
        const data = await requestJson("/api/billing-sources", {}, "billing discovery unavailable");
        if (request === this._billingSourcesRequest) this.billingSources = data;
      } catch (error) {
        if (request === this._billingSourcesRequest) this.billingSourcesError = error?.message || String(error);
      } finally {
        if (request === this._billingSourcesRequest) this.billingSourcesLoading = false;
      }
    },

    async toggleBillingSource(source, enabled) {
      if (!this.user.capabilities.administer || !this.billingSources || this.billingSourceBusy || this.billingSourcesLoading) return;
      const list = this.billingSources;
      this.billingSourceBusy = source.sourceId;
      this.billingSourcesError = "";
      try {
        const result = await requestJson(`/api/billing-sources/${encodeURIComponent(source.sourceId)}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled, expectedRevision: list.revision }),
        }, "Source update failed");
        list.revision = result.revision;
        source.enabled = result.enabled;
        this.billingSourceStarted = result.enabled;
      } catch (error) {
        this.billingSourcesError = error?.message || String(error);
      } finally {
        this.billingSourceBusy = "";
      }
    },

    // Access problems of a listed source are shown on its row.
    billingSourceIssues() {
      const sources = this.billingSources?.sources || [];
      return (this.billingSources?.discovery?.issues || []).filter((issue) => issue.code !== "access_unverified"
        || !sources.some((source) => source.sourceId === issue.sourceId && source.access?.status === "unverified"));
    },

    billingSourceRole(source, withScope = false) {
      const { status, roles = [] } = source.access || {};
      if (status === "denied") return "Access denied";
      if (roles.length) {
        return roles.map((role) => `${role.name}${role.inherited ? " (inherited)" : ""}${withScope ? ` — ${role.scope}` : ""}`).join("; ");
      }
      return status === "readable" ? "Read access" : "Unknown";
    },

    billingSourceWarning(source) {
      const status = source.access?.status;
      if (status === "denied") return "Restore the app identity's billing access to collect new data.";
      if (status !== "readable") return "Check the app identity's billing permissions, then reload.";
      return "";
    },

    // Months in a row read as one period, so that a gap stands out.
    billingSourceCoverage(data) {
      if (!data) return "No data";
      const periods = [];
      for (const { start, end } of data.coverage) {
        const last = periods[periods.length - 1];
        if (last && Date.parse(start) - Date.parse(last.end) <= 86400000) last.end = end;
        else periods.push({ start, end });
      }
      return `${periods.map(({ start, end }) => `${start} – ${end}`).join("; ")} (${formatStorageSize(data.bytes)})`;
    },

    billingSourceActions(source) {
      return [{
        label: "Manage cost details", disabled: !source.data?.costDetails,
        action: () => this.openFlush({ id: "cost_details", name: "Cost details" }, source.sourceId),
      }];
    },
  };
}
