"""Authorized planning inventory: the resources a user can simulate."""
from __future__ import annotations

from services.odcr_coverage import vm_list_metadata
from services.odcr_plan_inventory import SCOPE_NOTICE, load_planning_inventory


def build_plan_report(token, subscription_ids, *, locations, dimensions):
    rows, exclusions = load_planning_inventory(token, subscription_ids, locations=locations, dimensions=dimensions)
    return {"count": len(rows), "value": rows, "metadata": {
        **vm_list_metadata(), **dimensions.metadata(),
        "schemaVersion": 2, "exclusions": exclusions, "scopeNotice": SCOPE_NOTICE,
    }}
