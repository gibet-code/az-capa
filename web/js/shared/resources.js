const GENERIC_RESOURCE_ICON = "icons/generic-resource.svg";
const RESOURCE_TYPE_ICONS = Object.freeze({
  "microsoft.compute/virtualmachines": "icons/virtual-machine.svg",
  "microsoft.compute/virtualmachinescalesets": "icons/virtual-machine-scale-set.svg",
  "microsoft.containerservice/managedclusters/agentpools": "icons/aks-node-pool.svg",
});

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;",
  })[character]);
}

function resourceTypeIcon(resourceType) {
  const normalizedType = (resourceType || "").trim().toLowerCase();
  return RESOURCE_TYPE_ICONS[normalizedType] || GENERIC_RESOURCE_ICON;
}

function useGenericResourceIcon(event) {
  const image = event.currentTarget;
  if (!image.src.endsWith(GENERIC_RESOURCE_ICON)) image.src = GENERIC_RESOURCE_ICON;
}

function locationDisplay(row) {
  return row && (row.locationDisplayName || row.location) || "";
}

function formatCurrencyAmount(value, currency, currencyDisplay = "symbol") {
  if (value === null || value === undefined) return "—";
  if (!currency) return Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 });
  return new Intl.NumberFormat(undefined, {
    style: "currency", currency, currencyDisplay, maximumFractionDigits: 2,
  }).format(value);
}

function formatStorageSize(bytes) {
  if (!Number.isInteger(bytes) || bytes < 0) return "size unavailable";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes, unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit += 1;
  }
  let rounded = Math.round(value * 10) / 10;
  if (rounded >= 1000 && unit < units.length - 1) {
    rounded /= 1000;
    unit += 1;
  }
  return `${rounded} ${units[unit]}`;
}

function resourcePortalUrl(id) {
  return id ? `https://portal.azure.com/#resource${id}` : null;
}

function resourceCopyItems(record, label = "resource") {
  const items = [];
  if (record?.name) items.push({ label: `${label} name`, value: record.name });
  if (record?.id) items.push({ label: `${label === "resource" ? "" : label + " "}resource ID`, value: record.id });
  return items;
}

function createResourceActionsFeature() {
  return {
    copyMenu: null,
    resourcePortalUrl,
    resourceCopyItems,

    // Alpine evaluates x-bind once: pass a function when actions depend on data that can change.
    actionMenuTrigger(items, label) {
      return this.copyMenuTrigger(items, label, "Actions");
    },

    copyMenuTrigger(items, label, title = "Copy options") {
      return {
        type: "button",
        class: "resource-more",
        title,
        "aria-label": `${title} for ${label}`,
        "aria-haspopup": "menu",
        "aria-controls": "resource-copy-menu",
        ":aria-expanded"() { return this.copyMenu?.trigger === this.$el; },
        "@click.stop"(event) { this.openCopyMenu(items, event.currentTarget); },
        "@keydown.enter.stop"() {},
        "@keydown.space.stop"() {},
        "@keydown.arrow-down.prevent.stop"(event) { this.openCopyMenu(items, event.currentTarget); },
      };
    },

    openCopyMenu(source, trigger, align = "right") {
      if (this.copyMenu?.trigger === trigger) {
        this.closeCopyMenu();
        return;
      }
      const items = typeof source === "function" ? source() : source;
      if (!items.length || items.some((item) => typeof item.label !== "string" || !item.label
        || (typeof item.action !== "function" && (typeof item.value !== "string" || !item.value)))) {
        throw new Error("Menu requires nonempty text or callback actions.");
      }
      const rect = trigger.getBoundingClientRect();
      const width = Math.min(248, window.innerWidth - 16);
      const height = items.length * 36 + 14;
      this.copyMenu = {
        trigger, items: items.map((item) => ({ ...item })),
        anchorTop: rect.top, anchorLeft: rect.left,
        left: Math.max(8, Math.min(align === "left" ? rect.left : rect.right - width, window.innerWidth - width - 8)),
        top: rect.bottom + height + 4 <= window.innerHeight
          ? rect.bottom + 4 : Math.max(8, rect.top - height - 4),
      };
      this.$nextTick(() => {
        if (this.copyMenu?.trigger === trigger) {
          (this.$refs.copyMenu.querySelector("button:not([disabled])") || this.$refs.copyMenu).focus({ preventScroll: true });
        }
      });
    },

    copyMenuScrolled() {
      const menu = this.copyMenu;
      if (!menu) return;
      const rect = menu.trigger.getBoundingClientRect();
      if (!menu.trigger.isConnected || rect.top !== menu.anchorTop || rect.left !== menu.anchorLeft) this.closeCopyMenu();
    },

    closeCopyMenu(restoreFocus = true) {
      const trigger = this.copyMenu?.trigger;
      this.copyMenu = null;
      if (restoreFocus && trigger?.isConnected) trigger.focus({ preventScroll: true });
    },

    copyMenuKeydown(event) {
      if (!this.copyMenu) return false;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        this.closeCopyMenu();
        return true;
      }
      if (event.target.closest(".resource-copy-menu") && ["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        event.preventDefault();
        const items = [...this.$refs.copyMenu.querySelectorAll("button:not([disabled])")];
        if (!items.length) return true;
        const index = items.indexOf(event.target);
        const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
          : (index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
        items[next].focus();
        return true;
      }
      if (event.key !== "Tab") return false;
      event.preventDefault();
      const trigger = this.copyMenu.trigger;
      this.closeCopyMenu(false);
      const scope = trigger.closest('[role="dialog"]') || this.$root;
      const controls = [...scope.querySelectorAll(
        'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex="0"]'
      )].filter((element) => !element.closest(".resource-copy-menu") && element.getClientRects().length);
      const index = controls.indexOf(trigger);
      controls[(index + (event.shiftKey ? -1 : 1) + controls.length) % controls.length]?.focus();
      return true;
    },

    async copyMenuItem(item) {
      if (item.disabled) return;
      this.closeCopyMenu();
      if (typeof item.action === "function") {
        await item.action();
        return;
      }
      await this.copyText(item.value, item.label[0].toUpperCase() + item.label.slice(1));
    },

    async copyText(text, label = "Resource name") {
      try {
        await navigator.clipboard.writeText(text);
        this.notify(`${label} copied.`, "ok");
      } catch (error) {
        this.notify(`Failed to copy ${label.toLowerCase()}: ${error.message || error}`);
      }
    },
  };
}

function locationTableOptions(rows) {
  const locations = new Map();
  for (const row of rows) {
    if (!row.location) continue;
    locations.set(row.location, locationDisplay(row));
  }
  return [...locations.entries()]
    .map(([value, label]) => ({ value, label }))
    .sort((left, right) => left.label.localeCompare(right.label));
}

function resourceDeploymentFilterValue(row, mode) {
  if (!row || !row.logicalZone) return "Regional";
  const zone = mode === "physical" ? row.physicalZone : row.logicalZone;
  return zone ? `Zone ${zone}` : "Unresolved";
}

function resourceDeploymentDisplay(row, mode) {
  const value = resourceDeploymentFilterValue(row, mode);
  if (value === "Regional" || value === "Unresolved") return value;
  return `${mode === "physical" ? "Phy" : "Log"} ${value}`;
}
