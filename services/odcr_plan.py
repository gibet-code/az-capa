"""Authorized inventory and bounded, generation-consistent historical consumption."""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from functools import lru_cache

from services.cost_details_projection_loader import CostDetailsProjectionLoader
from services.odcr_coverage import vm_list_metadata
from services.odcr_history import (
    BUCKETS, MATCH_COLUMNS, HistoryMatcher, compute_hours, open_window, pricing_bucket,
)
from services.odcr_plan_inventory import SCOPE_NOTICE, load_planning_inventory
from services.odcr_resource_inventory import VM

_COLUMNS = [
    "Date", "Quantity", "UnitOfMeasure", "CostInBillingCurrency", "BillingCurrency", "PricingModel", "Term",
    *MATCH_COLUMNS,
]
_COVERAGE_REASON = "Some dates lack committed coverage from all participating billing sources."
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
    caveats = {row["id"]: list((caveats or {}).get(row["id"], [])) for row in rows}
    by_id = {row["id"]: row for row in rows}
    matcher = HistoryMatcher(rows)
    state: dict[str, dict] = {}
    historical_pools: dict[tuple[str, str], dict[str, _Measures]] = {}
    # Few distinct inputs repeat across many rows; both live only for this report.
    hours_for = lru_cache(maxsize=65536)(compute_hours)
    bucket_for = lru_cache(maxsize=1024)(pricing_bucket)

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
                day, quantity, unit, cost, currency, model, term, *evidence = record
                match = matcher.match(*evidence)
                if match.target is None:
                    if match.former_pool_group:
                        pools = historical_pools.setdefault(match.former_pool_group, {})
                        measures = pools.setdefault(evidence[1], _Measures())
                        measures.add(*hours_for(quantity, unit), currency, cost)
                    else:
                        warn(match.affected)
                    continue
                hours, reason = hours_for(quantity, unit)
                resource = state.setdefault(match.target, {"daily": {}, "mix": {}})
                daily = resource["daily"].setdefault(day.isoformat(), {
                    "measures": _Measures(), "instances": set(), "identityMissing": False,
                })
                daily["measures"].add(hours, reason, currency, cost)
                bucket = resource["mix"].setdefault(bucket_for(model, term), _Measures())
                bucket.add(hours, reason, currency, cost)
                if by_id[match.target]["resourceType"] != VM:
                    if match.instance is None:
                        daily["identityMissing"] = True
                    else:
                        daily["instances"].add(match.instance)

    with open_window(loader, today, _COLUMNS) as (metadata, window, coverage, read):
        if read is not None and by_id:
            consume(read)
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
        warn(matcher.group_pools[node_group], (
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
