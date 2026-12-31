"""What the hours of a line cost with each pricing model.

Pure calculations over billed hours and collected prices, for compute only: the Windows
licence of pay-as-you-go hours is never part of a price.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

HISTORICAL = "historical"
# Pricing buckets of the billing history, and their model.
BUCKET_MODELS = {"PAYG": "payg", "RI 1y": "ri1y", "RI 3y": "ri3y", "SP 1y": "sp1y", "SP 3y": "sp3y"}
MODELS = (HISTORICAL, *BUCKET_MODELS.values())
# A missing reservation can be replaced by the savings plan of the same term only.
_FALLBACKS = {"ri1y": "sp1y", "ri3y": "sp3y"}
# Reasons that a savings plan can solve.
_NO_RESERVATION = ("notSold", "noPrice")
_SAME_PRICE = 1e-6
# Corrections that cancel billed hours leave rounding residues.
_NOTHING = 1e-6


@dataclass(frozen=True)
class Billed:
    """Amortized cost and hours of one billing source, currency and pricing bucket."""

    source_id: str
    currency: str
    bucket: str
    cost: float
    hours: float


@dataclass(frozen=True)
class SizePrices:
    """Prices of a VM size in a region, in the currency of the bill.

    ``sources`` gives, per billing source and currency, hourly prices per model or the
    reason why there are none. ``reason`` applies to every source.
    """

    reason: str | None = None
    offers: frozenset[str] = frozenset()
    sources: Mapping[tuple[str, str], Mapping[str, float] | str] = field(default_factory=dict)

    def get(self, source_id: str, currency: str, model: str) -> float:
        if self.reason:
            raise _Unavailable(self.reason)
        prices = self.sources.get((source_id, currency), "noPriceSheet")
        if isinstance(prices, str):
            raise _Unavailable(prices)
        # Price sheets can list reservations that Azure no longer sells.
        if model != "payg" and model not in self.offers:
            raise _Unavailable("notSold")
        if model not in prices:
            raise _Unavailable("noPrice")
        return prices[model]


class _Unavailable(Exception):
    """Holds the reason code of the API."""


def _amounts(values: Mapping[str, float]) -> list[dict]:
    return [{"currency": currency, "hourly": hourly} for currency, hourly in sorted(values.items())]


def _net(billed: Iterable[Billed]) -> list[Billed]:
    """One item per billing source, currency and bucket, without those that were cancelled."""
    groups: dict[tuple[str, str, str], list[Billed]] = {}
    for item in billed:
        groups.setdefault((item.source_id, item.currency, item.bucket), []).append(item)
    net = [Billed(*key, math.fsum(item.cost for item in items), math.fsum(item.hours for item in items))
           for key, items in groups.items()]
    return [item for item in net if abs(item.hours) > _NOTHING or abs(item.cost) > _NOTHING]


def _current_cost(item: Billed, prices: SizePrices) -> float:
    """What these hours cost today, without the licence that a pay-as-you-go bill can include."""
    if item.bucket == "PAYG" and item.hours > _NOTHING:
        return prices.get(item.source_id, item.currency, "payg") * item.hours
    return item.cost


def _historical(billed: Sequence[Billed], prices: SizePrices, total: float) -> dict:
    """Average price of an hour, as one additive amount per billing currency.

    Dividing every currency by the same total hours keeps currencies separate without
    charging an unused hour once per currency.
    """
    costs: dict[str, list[float]] = {}
    for item in billed:
        costs.setdefault(item.currency, []).append(_current_cost(item, prices))
    hourly = {currency: math.fsum(values) / total for currency, values in costs.items()}
    if any(value <= 0 for value in hourly.values()):
        raise _Unavailable("noCost")
    return {"coveredChange": _amounts(dict.fromkeys(hourly, 0.0)), "unused": _amounts(hourly)}


def _chosen(billed: Sequence[Billed], prices: SizePrices, total: float, model: str, kept: Sequence[str]) -> dict:
    """Price of ``model``. Hours already on a ``kept`` model don't change."""
    offers = {(item.source_id, item.currency): prices.get(item.source_id, item.currency, model) for item in billed}
    price = next(iter(offers.values()))
    if (len({currency for _, currency in offers}) > 1
            or any(not math.isclose(value, price, rel_tol=_SAME_PRICE) for value in offers.values())):
        # Nobody knows yet which source will pay for the unused hours.
        raise _Unavailable("sourcesDiffer")
    change = math.fsum(
        price * item.hours - _current_cost(item, prices) for item in billed if BUCKET_MODELS.get(item.bucket) not in kept
    ) / total
    currency = billed[0].currency
    return {"coveredChange": _amounts({currency: change}), "unused": _amounts({currency: price})}


def pricing_mix(billed: Sequence[Billed], prices: SizePrices) -> list[dict]:
    """Hours per pricing model, with the price used for them and the one in the price sheet."""
    buckets: dict[str, list[Billed]] = {}
    for item in _net(billed):
        buckets.setdefault(item.bucket, []).append(item)

    def hourly(items: Sequence[Billed], hours: float, cost) -> list[dict] | None:
        costs: dict[str, list[float]] = {}
        try:
            for item in items:
                costs.setdefault(item.currency, []).append(cost(item))
        except _Unavailable:
            return None
        values = {currency: math.fsum(amounts) / hours for currency, amounts in costs.items()} if hours > 0 else {}
        return _amounts(values) if values and all(value > 0 for value in values.values()) else None

    result = []
    for bucket, items in sorted(buckets.items()):
        hours, model = math.fsum(item.hours for item in items), BUCKET_MODELS.get(bucket)
        result.append({
            "bucket": bucket, "hours": hours, "used": hourly(items, hours, lambda item: _current_cost(item, prices)),
            "sheet": hourly(items, hours, lambda item: prices.get(item.source_id, item.currency, model) * item.hours) if model else None,
        })
    return result


def line_pricing(billed: Sequence[Billed], prices: SizePrices) -> dict:
    """Every option of a line: change per covered hour, and price of an unused hour."""
    billed = _net(billed)
    if any(item.hours < -_NOTHING for item in billed):
        # An average with negative hours can be above or below every real price.
        return {model: {"unavailable": "negativeHours"} for model in MODELS}
    total = math.fsum(item.hours for item in billed)
    if total <= _NOTHING:
        return {model: {"unavailable": "noHours"} for model in MODELS}

    def option(model: str, kept: Sequence[str]) -> dict:
        try:
            if model == HISTORICAL:
                return _historical(billed, prices, total)
            return _chosen(billed, prices, total, model, kept)
        except _Unavailable as exc:
            return {"unavailable": str(exc)}

    result = {model: option(model, (model,)) for model in MODELS}
    for model, replacement in _FALLBACKS.items():
        if result[model].get("unavailable") in _NO_RESERVATION:
            fallback = option(replacement, (model, replacement))
            if "unavailable" not in fallback:
                result[model]["fallback"] = {"model": replacement, **fallback}
    return result
