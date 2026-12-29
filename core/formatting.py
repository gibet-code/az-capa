"""Shared deterministic display formatting."""
from __future__ import annotations


def format_storage_size(size_bytes: int) -> str:
    """Format nonnegative byte counts in decimal units with at most one decimal."""
    if type(size_bytes) is not int or size_bytes < 0:
        raise ValueError("Storage size must be a nonnegative integer byte count.")
    units = ("B", "KB", "MB", "GB", "TB")
    unit, divisor = 0, 1
    while size_bytes >= divisor * 1000 and unit < len(units) - 1:
        divisor *= 1000
        unit += 1
    tenths = (size_bytes * 10 + divisor // 2) // divisor
    if tenths >= 10_000 and unit < len(units) - 1:
        divisor *= 1000
        unit += 1
        tenths = (size_bytes * 10 + divisor // 2) // divisor
    whole, fraction = divmod(tenths, 10)
    return f"{whole}{'.' + str(fraction) if fraction else ''} {units[unit]}"
