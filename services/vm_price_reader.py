"""Read the VM prices of billing sources without knowing how they are collected or stored."""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

import pyarrow as pa
import pyarrow.compute as pc
from azure.core.exceptions import ResourceNotFoundError

from storage.vm_price_store import VmPriceStore


@dataclass(frozen=True)
class VmPrice:
    """Hourly compute prices of a meter, without any licence. None means no price."""

    currency: str
    payg: float | None
    ri1y: float | None
    ri3y: float | None
    sp1y: float | None
    sp3y: float | None


@dataclass(frozen=True)
class VmPriceSource:
    """Prices of ``month``: the latest available ones, not always the current month."""

    month: str
    collected_at: datetime
    projected_at: datetime


@dataclass(frozen=True)
class VmPrices:
    sources: dict[str, VmPriceSource]
    missing_sources: frozenset[str]
    prices: dict[tuple[str, str], VmPrice]

    def get(self, source_id: str, meter_id: str) -> VmPrice | None:
        return self.prices.get((source_id, meter_id.lower()))


class VmPriceReader:
    def __init__(self, store: VmPriceStore | None = None) -> None:
        self._store = store or VmPriceStore()

    def read(self, source_ids: Collection[str], meter_ids: Collection[str]) -> VmPrices:
        """Latest prices. A source that never had any is listed in ``missing_sources``."""
        try:
            return self._read(source_ids, meter_ids)
        except ResourceNotFoundError:
            # A newer projection replaced a file after its index was read.
            return self._read(source_ids, meter_ids)

    def _read(self, source_ids: Collection[str], meter_ids: Collection[str]) -> VmPrices:
        entries = self._store.entries()
        wanted = pa.array(sorted({meter_id.lower() for meter_id in meter_ids}), pa.string())
        sources, prices = {}, {}
        for source_id in set(source_ids).intersection(entries):
            entry = entries[source_id]
            sources[source_id] = VmPriceSource(
                entry["month"], datetime.fromisoformat(entry["collectedAt"]), datetime.fromisoformat(entry["projectedAt"]),
            )
            with self._store.open_parquet(entry["blob"], lambda: None) as file:
                table = file.read(use_threads=False)
            for row in table.filter(pc.is_in(table["MeterId"], wanted)).to_pylist():
                meter_id, currency = row.pop("MeterId"), row.pop("Currency")
                prices[source_id, meter_id] = VmPrice(currency, **row)
        return VmPrices(sources, frozenset(source_ids).difference(entries), prices)
