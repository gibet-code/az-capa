"""ODCR sizing calculations: past usage in, capacity reservation lines out.

Pure calculations over supplied evidence. Retrieval, authorization, storage and
presentation belong to callers. A single resource is a selection of one.
"""
from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

THRESHOLD = 0.9
MIN_OBSERVED_DAYS = 14
METRIC_TOLERANCE = 0.05
SHARING = ("all", "subscription", "none")

_DAY_HOURS = 24.0
_EPSILON = 1e-9
# Usage differences below one point do not justify a metrics request or a label.
_USAGE_TOLERANCE = 0.01
# Billing says how long instances ran, not when. These are its two extremes:
# instances overlap as much as possible, or as little as possible.
_STACKED, _SPREAD = "stacked", "spread"
_SCENARIOS = (_SPREAD, _STACKED)
_EXCLUSIONS = (
    ("dedicatedHost", "dedicatedHost"),
    ("vmSkuSupport", "sizeNotSupported"),
    ("regularPriority", "spot"),
)


@dataclass(frozen=True)
class SimulationResource:
    """Evidence for one authorized VM, scale set or AKS pool.

    ``instance_hours`` holds the billed hours of each instance, per day.
    ``running`` holds evenly spaced running counts per day, from metrics.
    ``priced`` holds billed cost and hours per currency at the current size,
    without Spot usage, and ``pricing_mix`` the same hours per pricing bucket.
    ``zones`` are physical zones, empty for a regional resource.
    """
    id: str
    subscription_id: str
    location: str
    size: str | None
    is_vm: bool
    zones: tuple[str, ...] = ()
    created: date | None = None
    requirements: Mapping[str, str] = field(default_factory=dict)
    instance_hours: Mapping[date, Sequence[float]] = field(default_factory=dict)
    priced: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    pricing_mix: Mapping[str, float] = field(default_factory=dict)
    running: Mapping[date, Sequence[float]] | None = None
    metrics_issue: str | None = None


def _levels(counts: Sequence[float]) -> list[float]:
    """Hours of one day during which each ranked slot is occupied."""
    width = _DAY_HOURS / len(counts)
    levels: list[float] = []
    for count, bins in Counter(counts).items():
        for slot in range(math.ceil(count)):
            if slot == len(levels):
                levels.append(0.0)
            levels[slot] += bins * width * min(1.0, count - slot)
    return levels


def _fill(known: list[float], loose: float) -> list[float]:
    """Add hours with unknown timing where they overlap least: lowest slot first."""
    result, slot = list(known), 0
    while loose > _EPSILON:
        if slot == len(result):
            result.append(0.0)
        added = min(_DAY_HOURS - result[slot], loose)
        result[slot] += added
        loose -= added
        slot += 1
    return result


def _average(days: Iterable[Sequence[float]], observed: int) -> list[float]:
    totals: list[float] = []
    for hours in days:
        totals.extend([0.0] * (len(hours) - len(totals)))
        for slot, value in enumerate(hours):
            totals[slot] += value
    return [total / (_DAY_HOURS * observed) for total in totals]


def _busy(usage: Iterable[float]) -> int:
    return sum(value >= THRESHOLD - _EPSILON for value in usage)


def _differs(left: Sequence[float], right: Sequence[float]) -> bool:
    return any(
        abs((left[slot] if slot < len(left) else 0.0) - (right[slot] if slot < len(right) else 0.0))
        > _USAGE_TOLERANCE for slot in range(max(len(left), len(right)))
    )


def observed_days(resource: SimulationResource, window: tuple[date, date], complete: Iterable[date]) -> list[date]:
    """Completely billed days since the resource started.

    A start day inside the window is usually partial, so observation begins on
    the next one. Usage before the creation date belongs to an earlier resource
    of the same name.
    """
    start, end = window
    began = resource.created
    if began is None:
        billed = [day for day, hours in resource.instance_hours.items()
                  if start <= day <= end and any(value > 0 for value in hours)]
        if not billed:
            return []
        # Usage on the first day of the window: the resource already existed.
        began = min(billed) if min(billed) > start else start - timedelta(days=1)
    first = start if began < start else began + timedelta(days=1)
    return sorted(day for day in set(complete) if first <= day <= end)


class _Observed:
    """One resource's ranked slots over its own observed days, per scenario."""

    def __init__(self, resource: SimulationResource, days: list[date]) -> None:
        self.resource = resource
        self.days = days
        self.day_set = frozenset(days)
        billed = {
            day: sorted((min(_DAY_HOURS, hours) for hours in resource.instance_hours.get(day, ())
                         if hours > 0), reverse=True)
            for day in days
        }
        self.issue = resource.metrics_issue
        self.running: dict[date, Sequence[float]] | None = None
        if resource.running is not None:
            self._use_metrics(resource.running, sum(map(sum, billed.values())))
        if self.running is not None:
            exact = {day: _levels(self.running[day]) for day in days if day in self.running}
            self.hours = {scenario: exact for scenario in _SCENARIOS}
        else:
            self.hours = {
                _STACKED: billed,
                _SPREAD: {day: _fill([], sum(hours)) for day, hours in billed.items()},
            }
        self.usage = {scenario: _average(self.hours[scenario].values(), len(days)) for scenario in _SCENARIOS}
        self.own = {scenario: _busy(self.usage[scenario]) for scenario in _SCENARIOS}
        self.zones: tuple[str | None, ...] = tuple(dict.fromkeys(resource.zones)) or (None,)

    def _use_metrics(self, running: Mapping[date, Sequence[float]], billed: float) -> None:
        # A VM can briefly report twice, but it is never more than one instance.
        counts = {
            day: [min(1.0, value) for value in running[day]] if self.resource.is_vm else running[day]
            for day in self.days if day in running
        }
        measured = sum(sum(values) * _DAY_HOURS / len(values) for values in counts.values())
        if abs(measured - billed) <= METRIC_TOLERANCE * billed:
            self.running = counts
        else:
            self.issue = "billingMismatch"

    @property
    def ambiguous(self) -> bool:
        return _differs(self.usage[_STACKED], self.usage[_SPREAD])

    def slots(self, zone: str | None, count: int, start: int = 0) -> range:
        """Ranked slots dealt to a zone in turn, so zones add up to the resource."""
        offset = self.zones.index(zone)
        step = len(self.zones)
        first = offset + step * max(0, math.ceil((start - offset) / step))
        return range(first, count, step)


def _assess(resources, window, complete):
    observed, excluded, short = [], {}, []
    for resource in sorted(resources, key=lambda item: item.id):
        reason = next((reason for key, reason in _EXCLUSIONS
                       if resource.requirements.get(key) == "Failed"), None)
        if reason is None and not resource.size:
            reason = "sizeUnknown"
        if reason:
            excluded.setdefault(reason, []).append(resource.id)
            continue
        days = observed_days(resource, window, complete)
        if len(days) < MIN_OBSERVED_DAYS:
            short.append((resource, len(days)))
        else:
            observed.append(_Observed(resource, days))
    return observed, excluded, short


def resources_needing_metrics(
    resources: Iterable[SimulationResource], window: tuple[date, date], complete: Iterable[date],
) -> list[str]:
    """Resources whose timing, unknown from billing, can change a result.

    Every part-time VM is included when there are at least two, because sharing
    options decide later which of them end up on the same line.
    """
    observed, _, _ = _assess(resources, window, complete)
    part_time = [item for item in observed if item.resource.is_vm and item.usage[_SPREAD]
                 and not item.own[_SPREAD]]
    groups = [item for item in observed if not item.resource.is_vm and item.ambiguous]
    return sorted(item.resource.id for item in [*groups, *(part_time if len(part_time) > 1 else [])])


def _balance_zones(observed: list[_Observed], sharing: str) -> None:
    """Give each extra instance to the zone that received the fewest so far."""
    extras: Counter = Counter()
    for item in observed:
        if len(item.zones) == 1:
            continue
        scope = _scope(item.resource, sharing)
        item.zones = tuple(sorted(item.zones, key=lambda zone: (extras[scope, zone], zone)))
        for zone in item.zones[:max(item.own.values()) % len(item.zones)]:
            extras[scope, zone] += 1


def _scope(resource: SimulationResource, sharing: str) -> tuple:
    return (
        resource.location.lower(), (resource.size or "").lower(),
        resource.subscription_id.lower() if sharing != "all" else None,
        resource.id if sharing == "none" else None,
    )


def _share(count: float, slots: range) -> float:
    """Part of a running count that occupies the given ranked slots."""
    return sum(min(1.0, count - slot) for slot in slots if slot < count)


def _shared_usage(members: list[_Observed], zone: str | None, scenario: str) -> tuple[list[float], list[str]]:
    """Pool the usage above each resource's own slots."""
    contributors = []
    for item in members:
        slots = item.slots(zone, len(item.usage[scenario]), item.own[scenario])
        if sum(item.usage[scenario][slot] for slot in slots) > _EPSILON:
            contributors.append((item, slots))
    if not contributors:
        return [], []
    # Days before the first contributor existed say nothing about their usage.
    days = max((item.days for item, _ in contributors), key=len)
    # Leftover counts per distinct running count, reused across thousands of bins.
    leftovers: list[dict[float, float]] = [{} for _ in contributors]
    result = []
    for day in days:
        series: list[float] | None = None
        loose: list[float] = []
        for (item, slots), cache in zip(contributors, leftovers):
            if day not in item.day_set:
                continue
            if item.running is None:
                hours = item.hours[scenario][day]
                loose.extend(hours[slot] for slot in slots if slot < len(hours))
                continue
            counts = item.running.get(day)
            if not counts:
                continue
            for count in set(counts).difference(cache):
                cache[count] = _share(count, slots)
            values = [cache[count] for count in counts]
            series = values if series is None else [a + b for a, b in zip(series, values, strict=True)]
        known = _levels(series) if series else []
        result.append(sorted([*known, *loose], reverse=True) if scenario == _STACKED else _fill(known, sum(loose)))
    return _average(result, len(days)), [item.resource.id for item, _ in contributors]


def _rates(members: Iterable[tuple[SimulationResource, int]]) -> list[dict]:
    """Average hourly price, as one additive amount per billing currency.

    Dividing every currency by the same total hours keeps currencies separate
    without charging an unused hour once per currency.
    """
    costs: dict[str, list[float]] = {}
    hours: list[float] = []
    for resource, zones in members:
        for currency, (cost, billed) in resource.priced.items():
            costs.setdefault(currency, []).append(cost / zones)
            hours.append(billed / zones)
    total = math.fsum(hours)
    amounts = {currency: math.fsum(values) for currency, values in costs.items()}
    if total <= 0 or any(amount <= 0 for amount in amounts.values()):
        return []
    return [{"basis": "historical", "currency": currency, "hourly": amount / total}
            for currency, amount in sorted(amounts.items())]


def _pricing_mix(members: Iterable[tuple[SimulationResource, int]]) -> list[dict]:
    hours: dict[str, list[float]] = {}
    for resource, zones in members:
        for bucket, value in resource.pricing_mix.items():
            hours.setdefault(bucket, []).append(value / zones)
    return [{"bucket": bucket, "hours": math.fsum(values)} for bucket, values in sorted(hours.items())]


def _line_id(key: tuple) -> str:
    return hashlib.sha256(repr(key).encode()).hexdigest()[:16]


def _line(key: tuple, members: list[_Observed], short: list[SimulationResource]) -> dict:
    zone = key[-1]
    outcomes = {}
    for scenario in _SCENARIOS:
        own = {item.resource.id: item.slots(zone, item.own[scenario]) for item in members}
        shared, sharing_ids = _shared_usage(members, zone, scenario)
        usage = [item.usage[scenario][slot] for item in members for slot in own[item.resource.id]]
        outcomes[scenario] = {
            "own": own, "shared": _busy(shared), "sharingIds": sharing_ids,
            "quantity": len(usage) + _busy(shared), "usage": sorted([*usage, *shared], reverse=True),
        }
    # An unresolved line starts at the top of its range. On equal quantities,
    # max keeps the first scenario, which has the better-used slots.
    chosen = max((outcomes[scenario] for scenario in _SCENARIOS), key=lambda outcome: outcome["quantity"])
    quantities = [outcome["quantity"] for outcome in outcomes.values()]
    resolved = min(quantities) == max(quantities)
    estimated = not resolved or _differs(outcomes[_STACKED]["usage"], outcomes[_SPREAD]["usage"])
    usage = [round(value, 4) for value in chosen["usage"]]
    while usage and usage[-1] == 0:
        usage.pop()
    contributions = [
        {"kind": "resource", "resourceId": resource_id, "slots": len(slots)}
        for resource_id, slots in chosen["own"].items() if len(slots) or resource_id not in chosen["sharingIds"]
    ]
    if chosen["sharingIds"]:
        contributions.append({"kind": "shared", "resourceIds": chosen["sharingIds"], "slots": chosen["shared"]})
    resources = sorted([*(item.resource for item in members), *short], key=lambda resource: resource.id)
    priced = [(resource, len(set(resource.zones)) or 1) for resource in resources]
    return {
        "lineId": _line_id(key),
        "location": key[0], "size": resources[0].size, "physicalZone": zone,
        "subscriptionId": key[2], "resourceId": key[3],
        "recommended": {
            "quantity": chosen["quantity"], "low": min(quantities), "high": max(quantities),
            "source": "estimate" if not resolved else
            "metrics" if any(item.running is not None for item in members) else "billing",
        },
        "slotUsage": usage, "usageEstimated": estimated,
        "zoneSplitEstimated": any(len(item.zones) > 1 for item in members),
        "rates": _rates(priced), "pricingMix": _pricing_mix(priced),
        "contributions": contributions,
        "tooLittleHistory": sorted(resource.id for resource in short),
        "metricsIssues": [{"resourceId": item.resource.id, "reason": item.issue}
                          for item in members if item.issue] if estimated else [],
        "warnings": [
            {"resourceId": resource.id, "code": code, "status": status}
            for resource in resources for code, status in sorted(resource.requirements.items())
            if status in ("Failed", "Unknown")
        ],
    }


def _group(resources, window, complete, sharing):
    if sharing not in SHARING:
        raise ValueError(f"Unknown sharing option: {sharing!r}")
    observed, excluded, short = _assess(resources, window, frozenset(complete))
    _balance_zones(observed, sharing)
    lines: dict[tuple, tuple[list[_Observed], list[SimulationResource]]] = {}
    for item in observed:
        for zone in item.zones:
            lines.setdefault((*_scope(item.resource, sharing), zone), ([], []))[0].append(item)
    # Kept as a line so that the user can still add capacity for them.
    for resource, _ in short:
        for zone in dict.fromkeys(resource.zones or (None,)):
            lines.setdefault((*_scope(resource, sharing), zone), ([], []))[1].append(resource)
    return lines, excluded, short


def build_running_count(
    resources: Iterable[SimulationResource], window: tuple[date, date], complete: Iterable[date],
    *, line_id: str, sharing: str = "all",
) -> dict | None:
    """Running instances over time for one line; None for an unknown line.

    Resources without metrics are spread evenly over each day. ``mixed`` says
    that this hides when some part-time instances ran.
    """
    complete = frozenset(complete)
    resources = list(resources)
    scope = next((_scope(resource, sharing) for resource in resources for zone in resource.zones or (None,)
                  if _line_id((*_scope(resource, sharing), zone)) == line_id), None)
    # Other scopes never affect a line, and assessing them dominates a large selection.
    resources = [resource for resource in resources if _scope(resource, sharing) == scope]
    lines, _, _ = _group(resources, window, complete, sharing)
    key = next((key for key in lines if _line_id(key) == line_id), None)
    if key is None:
        return None
    members, zone = lines[key][0], key[-1]
    measured = [item for item in members if item.running is not None]
    hourly = bool(measured)
    average: list[float | None] = []
    peak: list[float | None] = []
    days = [window[0] + timedelta(days=index) for index in range((window[1] - window[0]).days + 1)]
    for day in days:
        periods = 24 if hourly else 1
        if day not in complete:
            average.extend([None] * periods)
            peak.extend([None] * periods)
            continue
        flat = 0.0
        series: list[float] = []
        for item in members:
            if day not in item.day_set:
                continue
            if item.running is None:
                hours = item.hours[_SPREAD][day]
                flat += sum(hours[slot] for slot in item.slots(zone, len(hours))) / _DAY_HOURS
            elif counts := item.running.get(day):
                shares = {count: _share(count, item.slots(zone, math.ceil(count))) for count in set(counts)}
                values = [shares[count] for count in counts]
                series = [a + b for a, b in zip(series, values, strict=True)] if series else values
        size = len(series) // periods
        for index in range(periods):
            part = series[index * size:(index + 1) * size] or [0.0]
            average.append(round(flat + sum(part) / len(part), 4))
            peak.append(round(flat + max(part), 4))
    hidden = any(item.running is None and len(item.slots(zone, len(item.usage[_SPREAD]), item.own[_SPREAD]))
                 for item in members)
    return {
        "lineId": line_id, "start": window[0].isoformat(), "intervalMinutes": 60 if hourly else 1440,
        "source": "billing" if not hourly else "mixed" if hidden else "metrics",
        "average": average, "peak": peak if hourly else None,
    }


def build_shopping_list(
    resources: Iterable[SimulationResource], window: tuple[date, date], complete: Iterable[date],
    *, sharing: str = "all",
) -> dict:
    """Recommend a quantity per region, size and zone, with ranked slot usage.

    The recommendation counts slots busy at least 90% of the time: first each
    resource's own, then those kept busy together by the remaining usage.
    """
    lines, excluded, short = _group(resources, window, complete, sharing)
    return {
        "lines": [_line(key, *lines[key]) for key in sorted(lines, key=lambda key: tuple(part or "" for part in key))],
        "tooLittleHistory": [{"resourceId": resource.id, "observedDays": days} for resource, days in short],
        "excluded": [{"reason": reason, "resourceIds": ids} for reason, ids in sorted(excluded.items())],
    }
