"""Current state of the resources selected for a simulation, read as the caller."""
from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from clients.resource_graph import run_graph_query
from services import compute_skus, zone_mapping
from services.odcr_coverage import apply_odcr_eligibility, build_vm_graph_query, zone_mapping_pairs
from services.odcr_prerequisites import required_sku_rows
from services.odcr_protection import _base, _deduplicate
from services.odcr_resource_inventory import (
    VM, VMSS, POOL, build_aks_pool_query, build_uniform_vmss_query, normalized_id,
    reconcile_aggregate_resources,
)

UNKNOWN_ZONE = "unknown"
_QUERY_IDS = 100
_MAX_ID_QUERIES = 5


def _created(row: dict) -> str | None:
    config = row.get({VM: "configuration", VMSS: "modelConfiguration"}.get(row["resourceType"], ""))
    value = config.get("timeCreated") if isinstance(config, dict) else None
    return value[:10] if isinstance(value, str) and value else None


def _coerce_flags(rows: list[dict]) -> None:
    """ARG objectArray encodes projected booleans as 0/1, unlike nested native ones."""
    for row in rows:
        for field in (
            "_prerequisiteSourceUsable", "_tagEvidenceUsable", "_skuSourceUsable",
            "hasLegacyVMNVATag", "isVmssFlexible",
        ):
            if type(row.get(field)) is int and row[field] in (0, 1):
                row[field] = bool(row[field])


def _pool_node_groups(pools: list[dict]) -> dict[str, set[str | None]]:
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


def load_selection(token: str, resource_ids: Sequence[str], locations: Sequence[str]) -> tuple[list[dict], list[dict]]:
    """Return visible selected resources and the zone mappings of their regions.

    Resources that are not visible, not canonical or outside the locations are
    simply missing from the result; the caller decides what that means.
    """
    wanted = set(resource_ids)
    vm_ids = [value for value in resource_ids if "/microsoft.compute/virtualmachines/" in value]
    if len(vm_ids) > _QUERY_IDS * _MAX_ID_QUERIES:
        # One query per 100 VMs would use up the user's Resource Graph quota and fail their other pages.
        queries = [(build_vm_graph_query(), tuple(sorted({value.split("/")[2] for value in vm_ids})))]
    else:
        queries = [(build_vm_graph_query(resource_ids=vm_ids[start:start + _QUERY_IDS]), None)
                   for start in range(0, len(vm_ids), _QUERY_IDS)]
    aggregates = len(vm_ids) != len(wanted)
    if aggregates:
        # Pool and scale set ownership can only be decided from their whole subscription.
        subscriptions = tuple(sorted({value.split("/")[2] for value in wanted.difference(vm_ids)}))
        queries += [(build_uniform_vmss_query(), subscriptions), (build_aks_pool_query(), subscriptions)]
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda query: run_graph_query(query[0], token, subscription_ids=query[1]), queries))
    for collection in results:
        _coerce_flags(collection)
    rows = []
    if aggregates:
        *results, models, pools = results
        node_groups = _pool_node_groups(pools)
        for row in reconcile_aggregate_resources(models, pools):
            if row["resourceType"] == POOL and len(node_groups[row["id"]]) > 1:
                row["typeDetails"]["nodeResourceGroup"] = None
            rows.append(row)
    rows += [{**row, "resourceType": VM, "typeDetails": {}}
             for row in _deduplicate([row for result in results for row in result], VM).values()]
    allowed = {value.lower() for value in locations or ()}
    rows = [row for row in rows if row["id"] in wanted
            and (not allowed or str(row.get("location") or "").lower() in allowed)]
    pairs = zone_mapping_pairs(rows, [])
    mappings = zone_mapping.pipeline.get_mappings(pairs)
    compute_skus.pipeline.enrich_vm_rows(required_sku_rows(rows))
    apply_odcr_eligibility(rows)
    selection = []
    for row in sorted(rows, key=lambda row: row["id"]):
        placement = _base(row, row["id"], mappings)
        zones = placement["physicalZones"]
        selection.append({
            "id": row["id"], "resourceType": row["resourceType"], "name": placement["name"],
            "subscriptionId": placement["subscriptionId"], "resourceGroup": placement["resourceGroup"],
            "location": (placement["location"] or "").lower(), "size": placement["vmSize"],
            "zones": [UNKNOWN_ZONE] if zones is None else zones, "created": _created(row),
            "requirements": {item["key"]: item["status"] for item in row["odcrRequirements"]
                             if item["status"] in ("Failed", "Unknown")},
            "typeDetails": {key: row["typeDetails"].get(key) for key in ("nodeResourceGroup", "clusterName")},
        })
    return selection, [
        {"subscriptionId": subscription, "location": location, "logicalToPhysical": mappings[subscription, location]}
        for subscription, location in sorted(pairs) if mappings.get((subscription, location))
    ]
