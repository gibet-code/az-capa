"""Read collected price sheets without knowing how they are stored.

Use it only while holding the price sheet operation gate: a refresh can otherwise delete
the files being read.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime

import pyarrow as pa

from storage.price_sheet_store import PriceSheetStore

_BATCH_ROWS = 8192


@dataclass(frozen=True)
class PriceSheet:
    """One full sheet. ``generation`` changes whenever the sheet is collected again."""

    source_id: str
    source_name: str
    agreement_type: str
    month: str
    collected_at: datetime
    rows: int
    generation: str = field(repr=False)


class PriceSheetReader:
    def __init__(self, store: PriceSheetStore | None = None) -> None:
        self._store = store or PriceSheetStore()

    def sheets(self) -> list[PriceSheet]:
        """The latest sheet of each source, including sources disabled since."""
        return [PriceSheet(
            source_id=source_id, source_name=sheet["source"]["displayName"],
            agreement_type=sheet["source"]["agreementType"], month=sheet["month"],
            collected_at=datetime.fromisoformat(sheet["collectedAt"]), rows=sheet["rows"], generation=sheet["prefix"],
        ) for source_id, sheet in sorted(self._store.read_current()[0]["sheets"].items())]

    def _files(self, sheet: PriceSheet) -> list[dict]:
        manifest = self._store.get_json(sheet.generation + "manifest.json")
        if manifest is None:
            raise ValueError("The price sheet was replaced while it was being read.")
        return manifest["files"]

    def columns(self, sheet: PriceSheet) -> list[str]:
        """Columns of a sheet. They depend on the agreement type."""
        with self._store.open_parquet(self._files(sheet)[0]["blob"], lambda: None) as file:
            return file.schema_arrow.names

    def batches(self, sheet: PriceSheet, columns: list[str] | None = None) -> Iterator[pa.RecordBatch]:
        """Every row of a sheet, or a failure: never a part of it silently."""
        rows = 0
        for item in self._files(sheet):
            with self._store.open_parquet(item["blob"], lambda: None) as file:
                for batch in file.iter_batches(batch_size=_BATCH_ROWS, columns=columns, use_threads=False):
                    rows += batch.num_rows
                    yield batch
        if rows != sheet.rows:
            raise ValueError("The stored price sheet has an unexpected number of rows.")
