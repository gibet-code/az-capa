"""Find the compute meter of VM sizes without knowing how meters are collected or stored."""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from storage.vm_meter_store import VmMeterStore


@dataclass(frozen=True)
class VmMeter:
    """Linux compute meter, and commitments still sold: ``ri1y``, ``ri3y``, ``sp1y`` and ``sp3y``."""

    meter_id: str
    offers: frozenset[str]


@dataclass(frozen=True)
class VmMeters:
    collected_at: dict[str, datetime]
    missing_regions: frozenset[str]
    meters: dict[tuple[str, str], VmMeter]

    def get(self, size: str, region: str) -> VmMeter | None:
        return self.meters.get((size.lower(), region.lower()))


class VmMeterReader:
    def __init__(self, store: VmMeterStore | None = None) -> None:
        self._store = store or VmMeterStore()

    def read(self, sizes: Collection[tuple[str, str]]) -> VmMeters:
        """Latest meters of ``(size, region)`` pairs. A size without exactly one meter is absent."""
        wanted: dict[str, set[str]] = {}
        for size, region in sizes:
            wanted.setdefault(region.lower(), set()).add(size.lower())
        collected, meters = {}, {}
        for region, names in wanted.items():
            entry, data = self._region(region)
            if entry is None:
                continue
            collected[region] = datetime.fromisoformat(entry["collectedAt"])
            for size in names.intersection(data["sizes"]):
                found = data["sizes"][size]
                if found["meterId"]:
                    meters[size, region] = VmMeter(found["meterId"], frozenset(found["offers"]))
        return VmMeters(collected, frozenset(wanted).difference(collected), meters)

    def _region(self, region: str) -> tuple[dict | None, dict]:
        for _ in range(2):
            entry = self._store.entries().get(region)
            if entry is None:
                return None, {}
            data = self._store.get_json(entry["blob"])
            # A newer collection can replace the file after its index was read.
            if data is not None:
                return entry, data
        raise ValueError("The stored VM meters of a region are missing.")
