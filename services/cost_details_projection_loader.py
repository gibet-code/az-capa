"""Internal bounded evidence reader. Callers must enforce consumer authorization."""
from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

import pyarrow as pa
import pyarrow.compute as pc
from azure.core.exceptions import ResourceNotFoundError

from services.cost_details_projection_schema import BATCH_ROWS, SCHEMA, SCHEMA_VERSION, TRANSFORM_VERSION
from storage.cost_details_store import ReaderLease
from storage.cost_details_projection_store import CostDetailsProjectionStore


@dataclass(frozen=True)
class ProjectionSnapshot:
    """Source/month coverage and provenance, independent of stored file layout."""
    source_id: str
    billing_scope: str
    source_generation: str
    month: date
    start: date
    end: date
    published_at: datetime | None
    finalized_at: datetime | None
    finalization_reason: str | None
    input_row_count: int
    row_count: int


@dataclass(frozen=True)
class ProjectionMetadata:
    generation: str
    published_at: datetime
    cost_basis: Literal["AmortizedCost"]
    source_settings_revision: int
    enabled_source_ids: tuple[str, ...]
    snapshots: tuple[ProjectionSnapshot, ...]


@dataclass(frozen=True)
class ProjectionBatch:
    records: pa.RecordBatch
    snapshot: ProjectionSnapshot


def _timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _metadata(dataset: dict) -> ProjectionMetadata:
    snapshots = []
    for contribution in dataset["contributions"].values():
        source = contribution["input"]
        snapshots.append(ProjectionSnapshot(
            source_id=source["sourceId"], billing_scope=source["scope"],
            source_generation=source["generation"], month=date.fromisoformat(source["month"] + "-01"),
            start=date.fromisoformat(source["start"]), end=date.fromisoformat(source["end"]),
            published_at=_timestamp(source.get("updatedAt")),
            finalized_at=_timestamp(source.get("finalizedAt")),
            finalization_reason=source.get("finalizationReason"),
            input_row_count=source["rows"], row_count=contribution["rows"],
        ))
    return ProjectionMetadata(
        generation=dataset["generation"], published_at=datetime.fromisoformat(dataset["updatedAt"]),
        cost_basis=dataset["metric"], source_settings_revision=dataset["sourceSettings"]["revision"],
        enabled_source_ids=tuple(source["sourceId"] for source in dataset["sourceSettings"]["sources"]),
        snapshots=tuple(snapshots),
    )


class ProjectionRead:
    def __init__(self, store: CostDetailsProjectionStore, dataset: dict | None, reader: ReaderLease | None,
                 start: date, end: date, columns: list[str]) -> None:
        self._store = store
        self._dataset = dataset
        self._metadata = _metadata(dataset) if dataset is not None else None
        self._reader = reader
        self._start, self._end = start, end
        self._columns = tuple(columns)
        self._closed = False

    @property
    def metadata(self) -> ProjectionMetadata | None:
        return self._metadata

    @property
    def available(self) -> bool:
        return self._metadata is not None

    def batches(self) -> Iterator[ProjectionBatch]:
        if self._closed:
            raise RuntimeError("The projection read is closed.")
        if self._dataset is None or self._metadata is None:
            return
        names = list(dict.fromkeys(["Date", *self._columns]))
        for contribution, snapshot in zip(
            self._dataset["contributions"].values(), self._metadata.snapshots, strict=True,
        ):
            for index in range(contribution["pageCount"]):
                self._renew()
                page = self._store.get_json(contribution["prefix"] + f"pages/{index:08d}.json")
                if page is None:
                    raise ValueError("A published projection page is missing.")
                for shard in page["shards"]:
                    if shard["rows"] == 0:
                        continue
                    if shard["end"] < self._start.isoformat() or shard["start"] > self._end.isoformat():
                        continue
                    with self._store.open_parquet(shard["blob"], self._renew) as file:
                        if not file.schema_arrow.equals(SCHEMA):
                            raise ValueError("A published projection has an incompatible schema.")
                        for batch in file.iter_batches(batch_size=BATCH_ROWS, columns=names):
                            self._renew()
                            days = batch.column("Date")
                            selected = batch.filter(pc.and_(
                                pc.greater_equal(days, self._start), pc.less_equal(days, self._end),
                            )).select(self._columns)
                            if selected.num_rows:
                                yield ProjectionBatch(selected, snapshot)

    def _renew(self) -> None:
        if self._closed or self._reader is None:
            raise RuntimeError("The projection read is closed or unpinned.")
        self._reader.renew()


class CostDetailsProjectionLoader:
    def __init__(self, store: CostDetailsProjectionStore | None = None) -> None:
        self._store = store or CostDetailsProjectionStore()

    @contextmanager
    def open(self, start: date, end: date, columns: list[str] | None = None) -> Generator[ProjectionRead, None, None]:
        """One pinned generation, exact served provenance, and <=8192-row batches.

        Immutable metadata exposes logical coverage/provenance, never manifests,
        paths or shard descriptors. Enabled source IDs include uncollected sources;
        snapshots include retained disabled sources and zero-row contributions.
        No inventory, pricing, ownership, zero-filling or aggregation is applied.
        """
        if type(start) is not date or type(end) is not date or start > end:
            raise ValueError("Projection reads require an inclusive, ordered date range.")
        columns = list(SCHEMA.names if columns is None else columns)
        if not columns or len(set(columns)) != len(columns) or set(columns).difference(SCHEMA.names):
            raise ValueError("Projection columns must be nonempty, unique schema field names.")
        for _ in range(3):
            root, _ = self._store.read_current()
            dataset = (root or {}).get("dataset")
            if dataset is None:
                read = ProjectionRead(self._store, None, None, start, end, columns)
                try:
                    yield read
                finally:
                    read._closed = True
                return
            # Only acquisition of a now-retired entry point is retryable. Errors
            # after pinning must not mix a second generation into a partial read.
            pin = self._store.pin_snapshot(dataset["manifest"])
            try:
                lease = pin.__enter__()
            except ResourceNotFoundError:
                continue
            try:
                metadata = self._store.get_json(dataset["manifest"])
                if metadata is None or metadata != dataset:
                    raise ValueError("Published projection manifest does not match its pointer.")
                if (metadata["schemaVersion"] != SCHEMA_VERSION
                        or metadata["transformVersion"] != TRANSFORM_VERSION
                        or metadata["metric"] != "AmortizedCost"):
                    raise ValueError("Published projection version or cost basis is incompatible; refresh the projection.")
                read = ProjectionRead(self._store, metadata, ReaderLease(lease), start, end, columns)
                try:
                    yield read
                finally:
                    read._closed = True
                return
            finally:
                pin.__exit__(None, None, None)
        raise RuntimeError("Projection publication changed repeatedly or its manifest is missing; retry the read.")
