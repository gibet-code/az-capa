"""Caller-token planning inventory; no billing, decisions or capacity retrieval."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from clients.resource_graph import run_graph_query
from services.odcr_coverage import (
    apply_odcr_eligibility, build_vm_graph_query, project_vm_list_row, zone_mapping_pairs,
)
from services.odcr_prerequisites import required_sku_rows
from services.odcr_protection import _base, _deduplicate
from services.odcr_resource_inventory import (
    VM, POOL, build_aks_pool_query, build_uniform_vmss_query,
    normalized_id, reconcile_aggregate_resources,
)

SCOPE_NOTICE = (
    "Current authorized inventory only. Unsupported managed compute includes Batch, "
    "Machine Learning, Managed DevOps Pools and Data Explorer. Discovery is not an "
    "exhaustive managed-owner classifier. Current size and zones are not historical placement."
)
CONTINUITY = (
    "History follows logical ARM identity, not proven resource incarnation. "
    "Name/ID reuse and current membership do not prove historical ownership or concurrency."
)


def build_avd_query() -> str:
    return """DesktopVirtualizationResources
| where type =~ 'microsoft.desktopvirtualization/hostpools/sessionhosts'
| project id, resourceId = properties.resourceId, virtualMachineId = properties.virtualMachineId
| order by id asc"""


def build_databricks_query() -> str:
    return """resources
| where type =~ 'microsoft.databricks/workspaces'
| project id, managedResourceGroupId = properties.managedResourceGroupId
| order by id asc"""


def _guid(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def resource_group_id(resource_id: str | None) -> str | None:
    parts = (resource_id or "").split("/")
    if len(parts) >= 5 and parts[1] == "subscriptions" and parts[3] == "resourcegroups":
        return "/".join(parts[:5])
    return None


def coerce_flags(rows: list[dict]) -> None:
    """ARG objectArray encodes projected booleans as 0/1, unlike nested native ones."""
    for row in rows:
        for field in (
            "_prerequisiteSourceUsable", "_tagEvidenceUsable", "_skuSourceUsable",
            "hasLegacyVMNVATag", "isVmssFlexible",
        ):
            if type(row.get(field)) is int and row[field] in (0, 1):
                row[field] = bool(row[field])


def pool_node_groups(pools: list[dict]) -> dict[str, set[str | None]]:
    """Node resource groups reported per canonical pool; several are conflicting."""
    groups: dict[str, set[str | None]] = {}
    for row in pools:
        cluster = normalized_id(row.get("id"))
        name = str(row.get("name") or "").strip().lower()
        group = row.get("nodeResourceGroup")
        groups.setdefault(f"{cluster}/agentpools/{name}", set()).add(
            group.strip().lower() if isinstance(group, str) else None,
        )
    return groups


def load_planning_inventory(token: str, subscription_ids: tuple[str, ...], *, locations, dimensions):
    """Reconcile the complete scoped discovery before applying location filters."""
    if not subscription_ids:
        dimensions.enrich_rows([])
        return [], {"avdVms": 0, "databricksResources": 0}, {}
    queries = [
        build_vm_graph_query(), build_uniform_vmss_query(), build_aks_pool_query(),
        build_avd_query(), build_databricks_query(),
    ]
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(
            lambda query: run_graph_query(query, token, subscription_ids=subscription_ids), queries,
        ))
    vms, models, pools, hosts, workspaces = results
    for collection in (vms, models, pools):
        coerce_flags(collection)
    incarnations: dict[str, set[str | None]] = {}
    for row in vms:
        resource_id = normalized_id(row.get("id"))
        if not resource_id:
            raise ValueError("Planning VM inventory is missing a resource ID.")
        config = row.get("configuration")
        incarnations.setdefault(resource_id, set()).add(
            _guid(config.get("vmId")) if isinstance(config, dict) else None,
        )
    vms = list(_deduplicate(vms, VM).values())
    pool_groups = pool_node_groups(pools)
    aggregates = reconcile_aggregate_resources(models, pools)
    backing_ids = {
        model["id"] for pool in aggregates if pool["resourceType"] == POOL
        for model in [*pool["_backingVmss"], *pool["_ambiguousBackingVmss"]]
    }
    registrations: dict[str, set[str | None]] = {}
    for host in hosts:
        resource_id = normalized_id(host.get("resourceId"))
        if resource_id:
            registrations.setdefault(resource_id, set()).add(_guid(host.get("virtualMachineId")))
    managed_groups = {
        normalized_id(workspace.get("managedResourceGroupId")) for workspace in workspaces
        if normalized_id(workspace.get("managedResourceGroupId"))
    }
    selected_locations = {value.lower() for value in locations or ()}
    exclusions = {"avdVms": 0, "databricksResources": 0}
    rows, caveats = [], {}
    for row in [*vms, *aggregates]:
        resource_id = normalized_id(row.get("id"))
        if not resource_id:
            raise ValueError("Planning inventory is missing a canonical resource ID.")
        row["id"] = resource_id
        config = row.get("configuration")
        parent = normalized_id(
            (config.get("virtualMachineScaleSet") or {}).get("id")
        ) if isinstance(config, dict) and isinstance(config.get("virtualMachineScaleSet", {}), dict) else None
        if row["resourceType"] == VM and parent in backing_ids:
            continue
        if selected_locations and str(row.get("location") or "").lower() not in selected_locations:
            continue
        if resource_group_id(resource_id) in managed_groups:
            exclusions["databricksResources"] += 1
            continue
        incarnation = _guid(config.get("vmId")) if isinstance(config, dict) else None
        host_guids = registrations.get(resource_id)
        if (row["resourceType"] == VM and incarnation and host_guids == {incarnation}
                and incarnations[resource_id] == {incarnation}):
            exclusions["avdVms"] += 1
            continue
        issues = [CONTINUITY]
        if host_guids:
            issues.append("An AVD registration could not be confirmed against the current VM incarnation.")
        if row.get("_backingEvidenceReason"):
            issues.append(row["_backingEvidenceReason"])
        if row["resourceType"] == POOL:
            if len(pool_groups[resource_id]) > 1:
                row["typeDetails"]["nodeResourceGroup"] = None
                issues.append(
                    "Current node-resource-group inventory is conflicting; historical pool ownership is unresolved."
                )
            issues.append(
                "AKS history requires unique subscription/node-resource-group/historical-pool-name "
                "evidence; replaced models can contribute as logical pool continuity."
            )
        if row["resourceType"] == VM:
            row["typeDetails"] = {"isVmssFlexible": row.get("isVmssFlexible") is True}
            if parent:
                row["typeDetails"]["parentId"] = parent
        rows.append(row)
        caveats[resource_id] = issues
    from services import compute_skus, zone_mapping
    mappings = zone_mapping.pipeline.get_mappings(zone_mapping_pairs(rows, []))
    for row in rows:
        placement = _base(row, row["id"], mappings)
        row["logicalZones"], row["physicalZones"] = placement["logicalZones"], placement["physicalZones"]
    compute_skus.pipeline.enrich_vm_rows(required_sku_rows(rows))
    apply_odcr_eligibility(rows)
    dimensions.enrich_rows(rows)
    return [project_vm_list_row(row) for row in sorted(rows, key=lambda row: row["id"])], exclusions, caveats
