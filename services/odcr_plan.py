"""Authorized inventory and bounded, generation-consistent historical consumption."""
from __future__ import annotations

import json
import math
import re
import time
from datetime import date, datetime, timedelta, timezone

from core import settings
from core.units_of_measure import get_quantity
from services.cost_details_projection_loader import CostDetailsProjectionLoader, ProjectionMetadata
from services.odcr_coverage import vm_list_metadata
from services.odcr_plan_inventory import SCOPE_NOTICE, load_planning_inventory
from services.odcr_resource_inventory import VM, POOL, normalized_id

BUCKETS = ("PAYG", "RI 1y", "RI 3y", "SP 1y", "SP 3y", "Spot", "Unknown")
_COMPUTE_ID = re.compile(
    r"^/subscriptions/([^/]+)/resourcegroups/([^/]+)/providers/microsoft\.compute/"
    r"(virtualmachines|virtualmachinescalesets)/([^/]+)(?:/virtualmachines/([^/]+))?$"
)
_COLUMNS = [
    "Date", "ResourceId", "Quantity", "UnitOfMeasure", "CostInBillingCurrency",
    "BillingCurrency", "PricingModel", "Term", "AdditionalInfo", "Tags",
]
_COVERAGE_REASON = "Some dates lack committed coverage from all participating billing sources."
_QUANTITY_REASON = "Some matched records have a missing quantity."
_UNIT_REASON = "Some matched records have a missing, unsupported or dimensionally incompatible unit."
_IDENTITY_REASON = "Explicit billed-instance identity is missing or conflicting; row/model counts are not instances."


class StableSum:
    """Nonoverlapping float expansion bounded by float64's exponent range."""
    __slots__ = ("partials",)

    def __init__(self):
        self.partials: list[float] = []

    def add(self, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError("A historical aggregate is non-finite.")
        index = 0
        for partial in self.partials:
            if abs(value) < abs(partial):
                value, partial = partial, value
            high = value + partial
            if not math.isfinite(high):
                raise ValueError("A historical aggregate overflowed.")
            low = partial - (high - value)
            if low:
                self.partials[index] = low
                index += 1
            value = high
        self.partials[index:] = [value]

    def merge(self, other: StableSum) -> None:
        for partial in other.partials:
            self.add(partial)

    def total(self) -> float:
        value = math.fsum(self.partials)
        if not math.isfinite(value):
            raise ValueError("A historical aggregate is non-finite.")
        return value


class _Measures:
    __slots__ = ("hours", "valid", "reasons", "costs", "observations")

    def __init__(self):
        self.hours = StableSum()
        self.valid = 0
        self.reasons: set[str] = set()
        self.costs: dict[str, StableSum] = {}
        self.observations = 0

    def add(self, hours, reason, currency, cost):
        self.observations += 1
        if reason:
            self.reasons.add(reason)
        else:
            self.hours.add(hours)
            self.valid += 1
        self.costs.setdefault(currency, StableSum()).add(cost)

    def merge(self, other):
        self.observations += other.observations
        self.valid += other.valid
        self.reasons.update(other.reasons)
        self.hours.merge(other.hours)
        for currency, total in other.costs.items():
            self.costs.setdefault(currency, StableSum()).merge(total)

    def public(self, coverage):
        reasons = sorted(self.reasons)
        if coverage != "complete":
            reasons.append(_COVERAGE_REASON)
        unavailable = not self.valid and (bool(reasons) or coverage != "complete")
        return {
            "hours": {
                "value": None if unavailable else self.hours.total(),
                "state": "unavailable" if unavailable else "partial" if reasons else "complete",
                "reasons": reasons,
            },
            "costs": [{"currency": currency, "amount": total.total()}
                      for currency, total in sorted(self.costs.items())],
            "coverageState": coverage, "observationCount": self.observations,
        }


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


def _hours(quantity, unit):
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


def _evidence(raw) -> dict[str, set[str]]:
    """Retain conflicting duplicate/case-variant keys instead of last-key wins.

    EA exports omit the outer braces of Tags; both forms are the same evidence,
    so callers need not know the billing agreement type.
    """
    if not raw:
        return {}
    raw = raw.strip()
    if not raw.startswith("{"):
        raw = "{" + raw + "}"
    try:
        pairs = json.loads(raw, object_pairs_hook=lambda pairs: pairs)
    except (ValueError, TypeError):
        return {}
    if not isinstance(pairs, list):
        return {}
    result: dict[str, set[str]] = {}
    for pair in pairs:
        if not isinstance(pair, tuple) or len(pair) != 2:
            return {}
        key, value = pair
        if isinstance(key, str):
            result.setdefault(key.strip().lower(), set()).add(
                value.strip().lower() if isinstance(value, str) else "",
            )
    return result


def _coverage(metadata: ProjectionMetadata | None, today: date):
    cutoff = today - timedelta(days=settings.cost_finalization_lag_days())
    snapshots = metadata.snapshots if metadata else ()
    if not snapshots:
        return None, {
            "state": "unavailable", "days": [], "completeDates": [], "partialDates": [],
            "unavailableDates": [], "sourceCount": len(metadata.enabled_source_ids) if metadata else 0,
            "oldestPublishedAt": None,
        }
    end = min(cutoff, max(snapshot.end for snapshot in snapshots))
    start = end - timedelta(days=29)
    sources = set(metadata.enabled_source_ids) | {snapshot.source_id for snapshot in snapshots}
    days = []
    for index in range(30):
        day = start + timedelta(days=index)
        covered = {snapshot.source_id for snapshot in snapshots if snapshot.start <= day <= snapshot.end}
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


def _reconcile(left: _Measures, right: _Measures):
    def equal(a, b):
        if abs(a - b) > max(1e-9, 1e-12 * max(abs(a), abs(b))):
            raise ValueError("Historical daily/period/pricing aggregates do not reconcile.")
    equal(left.hours.total(), right.hours.total())
    if left.costs.keys() != right.costs.keys():
        raise ValueError("Historical aggregate currencies do not reconcile.")
    for currency in left.costs:
        equal(left.costs[currency].total(), right.costs[currency].total())


def aggregate_history(rows, loader, *, today=None, caveats=None):
    """Only public loader types cross this consumer boundary; probe never scans."""
    today = today or datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=settings.cost_finalization_lag_days())
    caveats = {row["id"]: list((caveats or {}).get(row["id"], [])) for row in rows}
    by_id = {row["id"]: row for row in rows}
    owners: dict[tuple[str, str, str], list[str]] = {}
    # Unmatched records can dominate a scan; never search every pool for each one.
    group_pools: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        if row["resourceType"] == POOL:
            key = (
                row["subscriptionId"].lower(),
                str(row["typeDetails"].get("nodeResourceGroup") or "").lower(),
                row["name"].lower(),
            )
            if all(key):
                owners.setdefault(key, []).append(row["id"])
                group_pools.setdefault(key[:2], []).append(row["id"])
    state: dict[str, dict] = {}
    historical_pools: dict[tuple[str, str], dict[str, _Measures]] = {}

    def warn(resource_ids, message=(
        "Some historical ownership evidence is missing, conflicting or ambiguous; unmatched records are omitted."
    )):
        for resource_id in resource_ids:
            if message not in caveats[resource_id]:
                caveats[resource_id].append(message)

    def consume(read):
        for batch in read.batches():
            columns = batch.records.to_pydict()
            for record in zip(*(columns[name] for name in _COLUMNS), strict=True):
                day, resource_id, quantity, unit, cost, currency, model, term, info_raw, tags_raw = record
                resource_id = normalized_id(resource_id)
                identity = _COMPUTE_ID.fullmatch(resource_id or "")
                if not identity:
                    continue
                tags = _evidence(tags_raw)
                pool_names = tags.get("aks-managed-poolname", set())
                candidates = set()
                if resource_id in by_id:
                    candidates.add(resource_id)
                matched_pools = []
                pool_name = None
                if len(pool_names) == 1:
                    pool_name = next(iter(pool_names))
                    matched_pools = owners.get((identity[1], identity[2], pool_name), [])
                    candidates.update(matched_pools)
                if len(pool_names) > 1 or len(matched_pools) > 1:
                    warn([*candidates, *group_pools.get((identity[1], identity[2]), [])])
                    continue
                if len(candidates) != 1:
                    affected = group_pools.get((identity[1], identity[2]), [])
                    if not candidates and affected and len(pool_names) == 1 and pool_name:
                        pools = historical_pools.setdefault((identity[1], identity[2]), {})
                        measures = pools.setdefault(pool_name, _Measures())
                        hours, reason = _hours(quantity, unit)
                        measures.add(hours, reason, currency, cost)
                    else:
                        warn([*candidates, *affected])
                    continue
                target = next(iter(candidates))
                row = by_id[target]
                if row["resourceType"] == POOL:
                    cluster_names = tags.get("aks-managed-cluster-name")
                    cluster_groups = tags.get("aks-managed-cluster-rg")
                    if (cluster_names and cluster_names != {str(row["typeDetails"].get("clusterName") or "").lower()}
                            or cluster_groups and cluster_groups != {row["resourceGroup"].lower()}):
                        warn([target])
                        continue
                hours, reason = _hours(quantity, unit)
                resource = state.setdefault(target, {"daily": {}, "mix": {}})
                daily = resource["daily"].setdefault(day.isoformat(), {
                    "measures": _Measures(), "instances": set(), "identityMissing": False,
                })
                daily["measures"].add(hours, reason, currency, cost)
                bucket = resource["mix"].setdefault(pricing_bucket(model, term), _Measures())
                bucket.add(hours, reason, currency, cost)
                if row["resourceType"] != VM:
                    info = _evidence(info_raw)
                    names = info.get("vmname", set())
                    # A VMSS model ID is not a billed-instance identity.
                    instance = identity[5] if identity[5] else next(iter(names)) if len(names) == 1 else None
                    if len(names) > 1 or not instance:
                        daily["identityMissing"] = True
                    else:
                        daily["instances"].add((resource_id, instance))

    for attempt in range(3):
        with loader.open(cutoff, cutoff, columns=["Date"]) as probe:
            metadata = probe.metadata
            window, coverage = _coverage(metadata, today)
        if window is None:
            break
        with loader.open(date.fromisoformat(window["start"]), date.fromisoformat(window["end"]),
                         columns=_COLUMNS) as read:
            if read.metadata is None or read.metadata.generation != metadata.generation:
                if attempt == 2:
                    raise RuntimeError("Projection generation changed repeatedly while selecting the report window.")
                continue
            if by_id:
                consume(read)
            break
    for node_group, pools in historical_pools.items():
        descriptions = []
        for name, measures in sorted(pools.items()):
            hours = measures.public(coverage["state"])["hours"]
            value = hours["value"]
            amount = "compute-hours unavailable"
            if value is not None:
                number = f"{value:,.2f}"
                if 0 < abs(value) < .01:
                    number = ("-" if value < 0 else "") + "<0.01"
                amount = f"{number} compute-hours"
            quality = "; partial" if hours["state"] == "partial" else ""
            descriptions.append(f"{name} ({amount} in this report's period{quality})")
        warn(group_pools[node_group], (
            "Billing history includes pools not found in the current pool list: "
            + ", ".join(descriptions) + ". Their records are excluded. "
            "This notice appears on all pools sharing the node resource group."
        ))
    details = {}
    for row in rows:
        resource = state.get(row["id"], {"daily": {}, "mix": {}})
        period, mix_total = _Measures(), _Measures()
        daily = []
        for day in coverage["days"]:
            observed = resource["daily"].get(day["date"])
            measures = observed["measures"] if observed else _Measures()
            period.merge(measures)
            reliable = row["resourceType"] != VM and (
                observed is not None and not observed["identityMissing"] or
                observed is None and day["state"] == "complete"
            )
            daily.append({
                "date": day["date"], **measures.public(day["state"]),
                "distinctInstances": {
                    "state": "complete" if reliable else "unavailable",
                    "value": len(observed["instances"]) if reliable and observed else 0 if reliable else None,
                    "reason": None if reliable else _IDENTITY_REASON if row["resourceType"] != VM
                    else "Not applicable to an individual VM.",
                },
            })
        for measures in resource["mix"].values():
            mix_total.merge(measures)
        _reconcile(period, mix_total)
        total_hours = period.hours.total()
        eligible = total_hours > 0 and all(
            measures.hours.total() >= 0 for measures in resource["mix"].values()
        )
        mix = []
        for bucket in BUCKETS:
            measures = resource["mix"].get(bucket, _Measures())
            public = measures.public(coverage["state"])
            mix.append({
                "bucket": bucket, "hours": public["hours"], "costs": public["costs"],
                "percentage": (measures.hours.total() / total_hours * 100) if eligible else None,
            })
        row["period"] = period.public(coverage["state"])
        details[row["id"]] = {
            "configuration": {key: value for key, value in row.items() if key != "period"},
            "caveats": caveats[row["id"]], "daily": daily, "pricingMix": mix,
            "percentageReason": None if eligible else
            "Pricing percentages require positive total observed hours and nonnegative net hours in every bucket.",
        }
    return {
        "generation": metadata.generation if metadata else None,
        "projectionState": "unavailable" if metadata is None else "available" if metadata.snapshots else "empty",
        "publishedAt": metadata.published_at.isoformat() if metadata else None,
        "window": window, "coverage": coverage,
    }, details


def build_plan_report(token, subscription_ids, *, locations, dimensions, loader=None, today=None):
    started = time.perf_counter()
    rows, exclusions, caveats = load_planning_inventory(
        token, subscription_ids, locations=locations, dimensions=dimensions,
    )
    inventory_seconds = time.perf_counter() - started
    historical_metadata, details = aggregate_history(
        rows, loader or CostDetailsProjectionLoader(), today=today, caveats=caveats,
    )
    metadata = vm_list_metadata()
    metadata.update(dimensions.metadata())
    metadata.update(historical_metadata)
    metadata.update({"schemaVersion": 1, "exclusions": exclusions, "scopeNotice": SCOPE_NOTICE})
    return {"count": len(rows), "metadata": metadata, "value": rows, "details": details}, {
        "inventory": inventory_seconds, "history": time.perf_counter() - started - inventory_seconds,
    }
