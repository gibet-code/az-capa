"""Schema-5 coverage queries, prerequisite projection and report orchestration."""
from __future__ import annotations

import re
from collections.abc import Iterable

from clients.resource_graph_kql import in_filter as _in_filter, normalize_values
from services.odcr_prerequisites import VM, VMSS, POOL, RESOURCE_TYPES, evaluate, validate_results

_ODCR_REQUIREMENT_DEFINITIONS = {
    "regularPriority": {
        "label": "Not an Azure Spot instance",
        "failureReason": "Spot VMs aren't supported by on-demand capacity reservations.",
    },
    "dedicatedHost": {
        "label": "No dedicated host",
        "failureReason": "VMs deployed on Azure Dedicated Hosts aren't supported by ODCR.",
    },
    "availabilitySet": {
        "label": "No availability set",
        "failureReason": "Availability sets aren't supported by ODCR. The VM's update-domain placement is inherited from this availability set and isn't reported as a separate failure.",
    },
    "proximityPlacementGroup": {
        "label": "No proximity placement group",
        "failureReason": "Proximity placement groups are an unsupported ODCR deployment constraint.",
    },
    "ultraDisk": {
        "label": "Ultra Disk capability disabled",
        "failureReason": "Ultra capability is enabled and is not supported by ODCR.",
    },
    "legacyVMNVA": {
        "label": "Eligible for the ODCR capacity SLA (no LegacyVMNVA tag)",
        "failureReason": "The ODCR SLA doesn't apply to deployments using the LegacyVMNVA tag.",
    },
    "vmssPlacementModel": {"label": "VMSS placement model"},
    "vmSkuSupport": {
        "label": "VM SKU supports ODCR",
        "failureReason": "This VM SKU doesn't support on-demand capacity reservations in this region.",
    },
    "hibernation": {
        "label": "Hibernation capability disabled",
        "failureReason": "Hibernation capability is enabled. Azure does not support associating this VM with a capacity reservation group.",
    },
}
for _key, _definition in _ODCR_REQUIREMENT_DEFINITIONS.items():
    _definition["applicableResourceTypes"] = (
        [VM] if _key in {"availabilitySet", "hibernation"} else
        [VMSS, POOL] if _key == "vmssPlacementModel" else list(RESOURCE_TYPES)
    )


def vm_list_metadata(business_context=None):
    return {
        "schemaVersion": 5,
        "odcrRequirements": {"definitions": [
            {"key": key, **definition} for key, definition in _ODCR_REQUIREMENT_DEFINITIONS.items()
        ]},
        "businessContext": business_context or {},
    }


def project_vm_list_row(row):
    """Keep the canonical row, not native evidence or superseded lifecycle fields."""
    validate_results(row, _ODCR_REQUIREMENT_DEFINITIONS)
    public = {
        field: row[field] for field in (
            "id", "resourceType", "subscriptionId", "subscriptionName", "resourceGroup",
            "name", "location", "locationDisplayName", "vmSize", "logicalZones", "physicalZones", "typeDetails",
            "capacityReservationGroupId", "capacityReservationGroupName", "configuredAssociation",
            "protection", "odcrSupportabilityStatus", "odcrCoverage", "businessContext",
        ) if field in row
    }
    if "typeDetails" not in public:
        public["typeDetails"] = {"isVmssFlexible": row.get("isVmssFlexible") is True} if row.get("resourceType") == VM else {}
    else:
        public["typeDetails"] = {key: value for key, value in public["typeDetails"].items()
                                 if key != "desiredInstanceCount"}
    requirements = row.get("odcrRequirements")
    explicit = []
    for requirement in requirements or []:
        result = {key: requirement[key] for key in ("key", "status")}
        reason = requirement.get("reason")
        if reason and reason != _ODCR_REQUIREMENT_DEFINITIONS.get(requirement["key"], {}).get("failureReason"):
            result["reason"] = reason
        for field in ("observedValue", "resourceId"):
            if requirement.get(field) is not None:
                result[field] = requirement[field]
        explicit.append(result)
    public["odcrRequirements"] = explicit if requirements is not None else None
    return public


def build_vm_graph_query(
    *, resource_groups: Iterable[str] | None = None, locations: Iterable[str] | None = None,
    deployment_types: Iterable[str] | None = None, vm_sizes: Iterable[str] | None = None,
    vmss_flexible: Iterable[str] | None = None, resource_ids: Iterable[str] | None = None,
) -> str:
    """Build VM inventory; report orchestration deliberately retrieves it unfiltered."""
    for value in normalize_values(deployment_types) or []:
        if value != "Regional" and not re.fullmatch(r"Zone [1-9][0-9]*", value):
            raise ValueError(f"Invalid deploymentType value: {value}. Expected Regional or Zone N.")
    for value in normalize_values(vmss_flexible) or []:
        if value.lower() not in {"true", "false"}:
            raise ValueError(f"Invalid vmssFlexible value: {value}. Expected true or false.")
    filters = [_in_filter(field, values) for field, values in (
        ("resourceGroup", resource_groups), ("location", locations),
        ("deploymentType", deployment_types), ("vmSize", vm_sizes), ("id", resource_ids),
    )]
    if vmss_flexible:
        filters.append("| where isVmssFlexible in (" + ", ".join(v.lower() for v in vmss_flexible) + ")")
    filter_kql = "\n".join(value for value in filters if value)
    return f"""resources
| where type =~ 'microsoft.compute/virtualmachines'
| extend vmSize = properties.hardwareProfile.vmSize,
    logicalZones = zones,
    logicalZone = tostring(zones[0]),
    isVmssFlexible = isnotnull(properties.virtualMachineScaleSet),
    configuration = properties,
    _skuSourceUsable = gettype(properties.hardwareProfile) == 'dictionary' and gettype(properties.hardwareProfile.vmSize) == 'string',
    _prerequisiteSourceUsable = gettype(properties) == 'dictionary',
    _prerequisiteKeys = bag_keys(properties),
    _prerequisiteConfiguration = bag_pack(
        'priority', properties.priority,
        'host', properties.host, 'hostGroup', properties.hostGroup,
        'availabilitySet', properties.availabilitySet,
        'proximityPlacementGroup', properties.proximityPlacementGroup,
        'additionalCapabilities', properties.additionalCapabilities),
    _tagEvidenceUsable = gettype(tags) == 'dictionary' or isnull(tags),
    hasLegacyVMNVATag = coalesce(array_index_of(parse_json(tolower(tostring(bag_keys(tags)))), 'legacyvmnva'), -1) >= 0
| extend deploymentType = iif(isempty(logicalZone), 'Regional', strcat('Zone ', logicalZone))
{filter_kql}
| join kind=leftouter (
    resourcecontainers
    | where type =~ 'microsoft.resources/subscriptions'
    | project subscriptionId, subscriptionName = name
) on subscriptionId
| project id = tolower(id), resourceType = tolower(type), subscriptionId, subscriptionName,
    resourceGroup, name, location, vmSize, logicalZones, isVmssFlexible, configuration,
    _skuSourceUsable, _prerequisiteSourceUsable, _prerequisiteKeys,
    _prerequisiteConfiguration, _tagEvidenceUsable, hasLegacyVMNVATag
| order by id asc"""


def build_capacity_reservation_graph_query():
    """Separate CRG/CR records retain native values and a stable pagination ID."""
    return """resources
| where type in~ ('microsoft.compute/capacityreservationgroups',
    'microsoft.compute/capacityreservationgroups/capacityreservations')
| project id = tolower(id), resourceType = tolower(type), subscriptionId, resourceGroup,
    name, location, logicalZones = zones, vmSize = sku.name, sku, properties
| order by id asc"""


def zone_mapping_pairs(resource_rows, reservation_rows):
    from services.odcr_protection import identifier
    pairs = set()
    for row in [*resource_rows, *reservation_rows]:
        resource_id = identifier(row.get("id"))
        location = row.get("location")
        subscription = resource_id.split("/")[2] if resource_id else row.get("subscriptionId")
        if isinstance(subscription, str) and subscription.strip() and isinstance(location, str) and location.strip():
            pairs.add((subscription.strip().lower(), location.strip().lower()))
    return pairs


def apply_physical_zones(vm_rows, reservation_rows, mappings):
    """Retained single-zone display helper used by Allocation Events, not Coverage."""
    for row in vm_rows:
        logical = str(row.get("logicalZone") or "").strip()
        pair = (
            str(row.get("subscriptionId") or "").strip().lower(),
            str(row.get("location") or "").strip().lower(),
        )
        physical = (mappings.get(pair) or {}).get(logical) if logical else None
        row["physicalZone"] = physical
        row["_physicalZoneResolved"] = not logical or bool(physical)


def apply_odcr_eligibility(rows):
    for row in rows:
        evaluate(row, _ODCR_REQUIREMENT_DEFINITIONS)
    return rows


def build_coverage_report(token, subscription_ids, *, filters, dimensions):
    """Orchestrate the report with no Azure Functions or per-resource ARM dependency."""
    from services import compute_skus, odcr_coverage_decisions, zone_mapping
    from services.odcr_prerequisites import required_sku_rows
    from services.odcr_resource_inventory import load_coverage_inventory, filter_aggregate_rows
    from services.odcr_protection import assess_protection

    vms, reservations, aggregates, children, timings = load_coverage_inventory(
        build_vm_graph_query(), token, subscription_ids,
    )
    rows = [*vms, *aggregates]
    all_models = [model for row in aggregates for model in row.get("_backingVmss", [])]
    mappings = zone_mapping.pipeline.get_mappings(zone_mapping_pairs(
        [*rows, *all_models, *children], reservations,
    ))
    details = assess_protection(rows, reservations, children, mappings)
    # These are presentation filters, never discovery or pressure filters.
    selected = filter_aggregate_rows(
        [row for row in rows if row["resourceType"] != VM],
        resource_groups=filters.get("resourceGroup"), locations=filters.get("location"),
        deployment_types=filters.get("deploymentType"), vm_sizes=filters.get("vmSize"),
        vmss_flexible=filters.get("vmssFlexible"),
    )
    for row in vms:
        if not filter_aggregate_rows(
            [row], resource_groups=filters.get("resourceGroup"), locations=filters.get("location"),
            deployment_types=filters.get("deploymentType"), vm_sizes=filters.get("vmSize"),
        ):
            continue
        flexible = filters.get("vmssFlexible")
        if flexible and str(row.get("isVmssFlexible") is True).lower() not in {v.lower() for v in flexible}:
            continue
        selected.append(row)
    rows = sorted(selected, key=lambda row: row["id"])
    compute_skus.pipeline.enrich_vm_rows(required_sku_rows(rows))
    apply_odcr_eligibility(rows)
    coverage = odcr_coverage_decisions.get_for_subscriptions({
        row["subscriptionId"] for row in rows if row.get("subscriptionId")
    })
    for row in rows:
        row["odcrCoverage"] = coverage.get(row["id"])
    dimensions.enrich_rows(rows)
    metadata = vm_list_metadata()
    metadata.update(dimensions.metadata())
    return {
        "count": len(rows), "metadata": metadata,
        "value": [project_vm_list_row(row) for row in rows], "protectionDetails": details,
    }, timings
