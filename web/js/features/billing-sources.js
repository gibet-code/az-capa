function createBillingSourcesFeature() {
  return {
    billingSources: null,
    billingSourcesLoading: false,
    billingSourcesError: "",
    billingSourceBusy: "",
    billingSourceStarted: false,
    formatStorageSize,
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

    // "2026-12" or a date of that month.
    billingSourceMonth(value) {
      if (!value) return "";
      const [year, month] = value.split("-").map(Number);
      return new Date(Date.UTC(year, month - 1)).toLocaleDateString("en", { month: "long", year: "numeric", timeZone: "UTC" });
    },

    billingSourceSheetLate(source) {
      const month = source.data?.priceSheet?.month;
      return !!month && source.enabled && month < new Date().toISOString().slice(0, 7);
    },

    billingSourceMonths(data) {
      return (data?.coverage || []).map(({ start, end, bytes }) => {
        const [year, month] = start.split("-").map(Number);
        const complete = Number(end.slice(8)) === new Date(Date.UTC(year, month, 0)).getUTCDate();
        const name = this.billingSourceMonth(start);
        return { start, end, label: complete ? name : `${name}, up to day ${Number(end.slice(8))}`, size: formatStorageSize(bytes) };
      });
    },

    billingSourceActions(source) {
      const flush = (id, name, data) => ({
        label: `Flush ${name.toLowerCase()}…`, disabled: !data,
        action: () => this.openFlush({ id, name }, source.sourceId),
      });
      return [
        flush("cost_details", "Cost details", source.data?.costDetails),
        flush("price_sheet", "Price sheet", source.data?.priceSheet),
      ];
    },
  };
}
