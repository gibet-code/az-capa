"""Azure-style dimensional quantity conversion, ported from az-toolbox.

Canonical magnitudes use bytes and seconds; count modifiers are dimensionless.
Month and year retain the reference helper's 30-day and 365-day conventions.
"""
from __future__ import annotations

import re

_FACTOR_SUFFIX_MULTIPLIERS = {
    "k": 1e3, "m": 1e6, "b": 1e9, "g": 1e9, "t": 1e12,
}
_FACTOR_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)([kmbgt])?(?=\s|/|$)", re.IGNORECASE,
)
_DATA_UNITS = {
    "b": 1, "byte": 1, "bytes": 1,
    "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "pb": 1e15,
    "kib": 2**10, "mib": 2**20, "gib": 2**30, "tib": 2**40, "pib": 2**50,
}
_TIME_UNITS = {
    "second": 1, "seconds": 1, "minute": 60, "minutes": 60,
    "hour": 3600, "hours": 3600, "day": 86400, "days": 86400,
    "month": 30 * 86400, "months": 30 * 86400,
    "year": 365 * 86400, "years": 365 * 86400,
}
_COUNT_TOKENS = {
    "unit", "units", "count", "counts", "api", "call", "calls",
    "rotation", "rotations", "iops", "transaction", "transactions",
}


def _parse_factor(s: str) -> tuple[float, str]:
    match = _FACTOR_RE.match(s)
    if not match:
        return 1.0, s
    factor = float(match.group(1))
    suffix = match.group(2)
    if suffix:
        factor *= _FACTOR_SUFFIX_MULTIPLIERS[suffix.lower()]
    return factor, s[match.end():]


def _parse_dim_part(part: str) -> tuple[float, tuple[int, int]]:
    magnitude = 1.0
    data_power = time_power = 0
    for token in part.split():
        normalized = token.lower()
        if normalized in _DATA_UNITS:
            magnitude *= _DATA_UNITS[normalized]
            data_power += 1
        elif normalized in _TIME_UNITS:
            magnitude *= _TIME_UNITS[normalized]
            time_power += 1
        elif normalized not in _COUNT_TOKENS:
            raise ValueError(f"Unknown unit token: {token!r}")
    return magnitude, (data_power, time_power)


def _parse_qualifier(qual: str) -> tuple[float, tuple[int, int]]:
    qual = qual.strip()
    if not qual:
        return 1.0, (0, 0)
    parts = qual.split("/")
    if len(parts) > 2:
        raise ValueError(f"Cannot parse qualifier (too many '/'): {qual!r}")
    numerator, dimension = _parse_dim_part(parts[0])
    if len(parts) == 2:
        denominator, denominator_dimension = _parse_dim_part(parts[1])
        return numerator / denominator, (
            dimension[0] - denominator_dimension[0],
            dimension[1] - denominator_dimension[1],
        )
    return numerator, dimension


def _parse_uom(uom: str | None) -> tuple[float, tuple[int, int]]:
    if uom is None:
        return 1.0, (0, 0)
    factor, rest = _parse_factor(uom)
    magnitude, dimension = _parse_qualifier(rest)
    return factor * magnitude, dimension


def get_quantity(source_unit_of_measure: str, quantity: float, target_unit_of_measure: str) -> float:
    """Convert compatible factors/dimensions; unknown tokens raise ValueError."""
    source_magnitude, source_dimension = _parse_uom(source_unit_of_measure)
    target_magnitude, target_dimension = _parse_uom(target_unit_of_measure)
    if source_dimension != target_dimension:
        raise ValueError(
            f"Incompatible UoM dimensions: {source_unit_of_measure!r} {source_dimension} "
            f"-> {target_unit_of_measure!r} {target_dimension}."
        )
    return quantity * source_magnitude / target_magnitude
