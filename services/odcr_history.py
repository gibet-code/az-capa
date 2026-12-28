"""Matching of projected billing history to current authorized resources.

One owner for the rules shared by the historical report and the simulation.
Callers supply authorized inventory rows; the loader is not an authorization
boundary.
"""
from __future__ import annotations

import math
import re
from contextlib import contextmanager
from datetime import date, timedelta, timezone
from functools import lru_cache
from typing import NamedTuple

from core import settings
from core.units_of_measure import get_quantity
from services.cost_details_projection_loader import ProjectionMetadata, ProjectionSnapshot
from services.odcr_resource_inventory import POOL, normalized_id

BUCKETS = ("PAYG", "RI 1y", "RI 3y", "SP 1y", "SP 3y", "Spot", "Unknown")
MATCH_COLUMNS = [
    "ResourceId", "AksPoolName", "AksClusterName", "AksClusterResourceGroup", "VmName", "EvidenceConflicts",
]
_COMPUTE_ID = re.compile(
    r"^/subscriptions/([^/]+)/resourcegroups/([^/]+)/providers/microsoft\.compute/"
    r"(virtualmachines|virtualmachinescalesets)/([^/]+)(?:/virtualmachines/([^/]+))?$"
)
_QUANTITY_REASON = "Some matched records have a missing quantity."
_UNIT_REASON = "Some matched records have a missing, unsupported or dimensionally incompatible unit."


def pricing_bucket(model, term) -> str:
    model = (model or "").strip().lower()
    term = (term or "").strip().lower()
    if model == "ondemand":
        return "PAYG"
    if model == "spot":
        return "Spot"
    years = {"12": "1y", "1year": "1y", "p1y": "1y",
             "36": "3y", "3years": "3y", "3year": "3y", "p3y": "3y"}.get(term)
    prefix = {"reservation": "RI", "savingsplan": "SP"}.get(model)
    return f"{prefix} {years}" if prefix and years else "Unknown"


def compute_hours(quantity, unit):
    if quantity is None:
        return None, _QUANTITY_REASON
    if not isinstance(unit, str) or not unit.strip():
        return None, _UNIT_REASON
    try:
        hours = get_quantity(unit, quantity, "1 Hour")
    except ValueError:
        return None, _UNIT_REASON
    if not math.isfinite(hours):
        raise ValueError("Converted historical hours are non-finite.")
    return hours, None


def _reliable_end(snapshot: ProjectionSnapshot, lag: timedelta) -> date:
    """Last day already settled when collected; later days hold only part of their usage."""
    if snapshot.published_at is None:
        return snapshot.end
    return min(snapshot.end, snapshot.published_at.astimezone(timezone.utc).date() - lag)


def billing_coverage(metadata: ProjectionMetadata | None, today: date):
    lag = timedelta(days=settings.cost_finalization_lag_days())
    cutoff = today - lag
    snapshots = metadata.snapshots if metadata else ()
    if not snapshots:
        return None, {
            "state": "unavailable", "days": [], "completeDates": [], "partialDates": [],
            "unavailableDates": [], "sourceCount": len(metadata.enabled_source_ids) if metadata else 0,
            "oldestPublishedAt": None,
        }
    ends = {snapshot: _reliable_end(snapshot, lag) for snapshot in snapshots}
    end = min(cutoff, max(ends.values()))
    start = end - timedelta(days=29)
    sources = set(metadata.enabled_source_ids) | {snapshot.source_id for snapshot in snapshots}
    days = []
    for index in range(30):
        day = start + timedelta(days=index)
        covered = {snapshot.source_id for snapshot in snapshots if snapshot.start <= day <= ends[snapshot]}
        days.append({
            "date": day.isoformat(),
            "state": "complete" if covered == sources else "partial" if covered else "unavailable",
            "coveredSourceCount": len(covered), "sourceCount": len(sources),
        })
    timestamps = [snapshot.published_at for snapshot in snapshots if snapshot.published_at is not None]
    return {"start": start.isoformat(), "end": end.isoformat(), "days": 30}, {
        "state": "complete" if all(day["state"] == "complete" for day in days) else (
            "partial" if any(day["coveredSourceCount"] for day in days) else "unavailable"
        ),
        "days": days, "sourceCount": len(sources),
        **{state + "Dates": [day["date"] for day in days if day["state"] == state]
           for state in ("complete", "partial", "unavailable")},
        "oldestPublishedAt": min(timestamps).isoformat() if timestamps else None,
    }


@contextmanager
def open_window(loader, today: date, columns: list[str]):
    """Yield metadata, window, coverage and a read of one consistent generation.

    The window comes from metadata alone. Without one, the read is None.
    """
    cutoff = today - timedelta(days=settings.cost_finalization_lag_days())
    for _ in range(3):
        with loader.open(cutoff, cutoff, columns=["Date"]) as probe:
            metadata = probe.metadata
            window, coverage = billing_coverage(metadata, today)
        if window is None:
            yield metadata, window, coverage, None
            return
        with loader.open(date.fromisoformat(window["start"]), date.fromisoformat(window["end"]),
                         columns=columns) as read:
            if read.metadata is not None and read.metadata.generation == metadata.generation:
                yield metadata, window, coverage, read
                return
    raise RuntimeError("Projection generation changed repeatedly while selecting the report window.")


class Match(NamedTuple):
    """``target`` is the only owner. Otherwise ``affected`` resources lack evidence."""
    target: str | None = None
    # Billed scale set and instance name; None when the evidence is missing.
    instance: tuple[str, str] | None = None
    affected: tuple[str, ...] = ()
    # Node resource group whose history names a pool that no longer exists.
    former_pool_group: tuple[str, str] | None = None


class HistoryMatcher:
    def __init__(self, rows) -> None:
        self._rows = {row["id"]: row for row in rows}
        self._owners: dict[tuple[str, str, str], list[str]] = {}
        # Unmatched records can dominate a scan; never search every pool for each one.
        self.group_pools: dict[tuple[str, str], list[str]] = {}
        for row in rows:
            if row["resourceType"] == POOL:
                key = (
                    row["subscriptionId"].lower(),
                    str(row["typeDetails"].get("nodeResourceGroup") or "").lower(),
                    row["name"].lower(),
                )
                if all(key):
                    self._owners.setdefault(key, []).append(row["id"])
                    self.group_pools.setdefault(key[:2], []).append(row["id"])
        # A resource repeats for every day and price, with the same evidence.
        self.match = lru_cache(maxsize=65536)(self._match)

    def _match(self, resource_id, pool_name, cluster_name, cluster_group, vm_name, conflicts) -> Match:
        conflicts = conflicts.split(",") if conflicts else ()
        resource_id = normalized_id(resource_id)
        identity = _COMPUTE_ID.fullmatch(resource_id or "")
        if not identity:
            return Match()
        group = (identity[1], identity[2])
        pools = self._owners.get((*group, pool_name), []) if pool_name else []
        candidates = {*pools, *([resource_id] if resource_id in self._rows else [])}
        neighbours = self.group_pools.get(group, [])
        if "AksPoolName" in conflicts or len(pools) > 1:
            return Match(affected=(*candidates, *neighbours))
        if len(candidates) != 1:
            if not candidates and neighbours and pool_name:
                return Match(former_pool_group=group)
            return Match(affected=(*candidates, *neighbours))
        target = next(iter(candidates))
        row = self._rows[target]
        if row["resourceType"] == POOL:
            expected_name = str(row["typeDetails"].get("clusterName") or "").lower()
            if ("AksClusterName" in conflicts or "AksClusterResourceGroup" in conflicts
                    or cluster_name is not None and cluster_name != expected_name
                    or cluster_group is not None and cluster_group != row["resourceGroup"].lower()):
                return Match(affected=(target,))
        # A VMSS model ID is not a billed-instance identity.
        instance = identity[5] or vm_name
        known = instance and "VmName" not in conflicts
        return Match(target, (resource_id, instance) if known else None)
