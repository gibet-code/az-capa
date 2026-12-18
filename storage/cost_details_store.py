"""Private report receipts, staged bytes and immutable Parquet snapshot manifests."""
from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from itertools import islice
from tempfile import TemporaryFile
from time import monotonic
from typing import BinaryIO

import pyarrow as pa
import pyarrow.parquet as pq
from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import ContentSettings

from core import settings
from .blob import blob_service_client

PREFIX = "cost-details-preview/"
CURRENT = PREFIX + "current.json"
SCHEMA_VERSION = 2
READ_BYTES = 2 * 1024 * 1024
PARQUET_READ_BYTES = 8 * 1024 * 1024
_READ_BATCH_ROWS = 8192


def _snapshot_identity(snapshot: dict) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _read_cursor(identity: str, page: int, shard: int, rows: int, shards: int) -> str:
    return base64.b64encode(json.dumps(
        [1, identity, page, shard, rows, shards], separators=(",", ":"),
    ).encode()).decode()


class CostDetailsChunk:
    def __init__(self, cursor: str | None, progress: float, renew: Callable[[], None], *,
                 complete: bool = False, file: pq.ParquetFile | None = None, rows: int = 0) -> None:
        self.cursor = cursor
        self.progress = progress
        self.complete = complete
        self.schema = file.schema_arrow if file is not None else None
        self._file, self._expected_rows, self._renew = file, rows, renew
        self._started = self._consumed = self._closed = False

    def renew(self) -> None:
        if self._closed:
            raise RuntimeError("The Cost Details chunk is closed.")
        self._renew()

    def batches(self, columns: list[str] | None = None) -> Iterator[pa.RecordBatch]:
        if self._closed or self._started:
            raise RuntimeError("The Cost Details chunk is closed or already consumed.")
        if columns is not None and (
            self.schema is None or not columns or len(set(columns)) != len(columns)
            or set(columns).difference(self.schema.names)
        ):
            raise ValueError("Cost Details columns must be nonempty, unique input schema field names.")
        self._started = True
        rows = 0
        if self._file is not None:
            for batch in self._file.iter_batches(batch_size=_READ_BATCH_ROWS, columns=columns):
                self.renew()
                rows += batch.num_rows
                yield batch
        if rows != self._expected_rows:
            raise ValueError("Cost Details decoded row count does not match committed input.")
        self._consumed = True


class CostDetailsSnapshotRead(ExitStack):
    """One renewable pin, immutable manifest and descriptor page per read session."""
    def __init__(self, store: CostDetailsStore) -> None:
        super().__init__()
        self._store = store
        self._snapshot: dict | None = None
        self._identity = ""
        self._manifest: dict = {}
        self._reader: ReaderLease | None = None
        self._page_index: int | None = None
        self._page: dict = {}
        self._closed = False
        self._reading = False

    @staticmethod
    def legacy_cursor(snapshot: dict, *, page: int, shard: int, rows: int, shards: int) -> str:
        """Translate the original persisted projection position without rereading data."""
        return _read_cursor(_snapshot_identity(snapshot), page, shard, rows, shards)

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._closed = True

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self._closed = True

    def _required_json(self, name: str) -> dict:
        value = self._store.get_json(name)
        if value is None:
            raise ValueError("A committed Cost Details manifest or page is missing.")
        return value

    def _renew(self) -> None:
        if self._closed or self._reader is None:
            raise RuntimeError("The Cost Details read is closed or unpinned.")
        self._reader.renew()

    def _pin(self, snapshot: dict) -> None:
        if snapshot != self._snapshot:
            super().__exit__(None, None, None)
            self._snapshot = None
            self._page_index = None
            self._page = {}
            pin = self.enter_context(self._store.pin_snapshot(snapshot["manifest"]))
            self._reader = ReaderLease(pin)
            manifest = self._required_json(snapshot["manifest"])
            if (snapshot.get("metric") != "AmortizedCost"
                    or manifest.get("schemaVersion") != SCHEMA_VERSION
                    or manifest.get("metric") != "AmortizedCost"
                    or any(manifest["summary"].get(field) != snapshot.get(field) for field in (
                        "key", "generation", "sourceId", "scope", "month", "start", "end",
                        "rows", "shardCount", "prefix", "manifest",
                    ))):
                raise ValueError("Cost Details input manifest does not match committed provenance.")
            self._manifest = manifest
            self._snapshot = snapshot
            self._identity = _snapshot_identity(snapshot)
        self._renew()

    def _position(self, cursor: str | None) -> tuple[int, int, int, int]:
        if cursor is None:
            return 0, 0, 0, 0
        if not isinstance(cursor, str):
            raise ValueError("Invalid Cost Details read cursor.")
        try:
            value = json.loads(base64.b64decode(cursor, validate=True))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid Cost Details read cursor.") from exc
        if (not isinstance(value, list) or len(value) != 6 or value[:2] != [1, self._identity]
                or any(type(number) is not int or number < 0 for number in value[2:])):
            raise ValueError("Cost Details read cursor is invalid or belongs to a different snapshot.")
        return value[2], value[3], value[4], value[5]

    @contextmanager
    def step(self, snapshot: dict, cursor: str | None = None):
        if self._closed or self._reading:
            raise RuntimeError("The Cost Details read is closed or already reading a chunk.")
        self._reading = True
        try:
            self._pin(snapshot)
            page_index, shard_index, rows, shards = self._position(cursor)
            if (page_index > self._manifest["pageCount"] or rows > snapshot["rows"]
                    or shards > snapshot["shardCount"]):
                raise ValueError("Cost Details read cursor is outside the committed snapshot.")
            progress = shards / max(1, snapshot["shardCount"])
            if page_index == self._manifest["pageCount"]:
                if shard_index or rows != snapshot["rows"] or shards != snapshot["shardCount"]:
                    raise ValueError("Cost Details row/file accounting does not match committed input.")
                chunk = CostDetailsChunk(None, 1.0, self._renew, complete=True)
                try:
                    yield chunk
                finally:
                    chunk._closed = True
                return
            if self._page_index != page_index:
                self._page = self._required_json(self._manifest["pagePrefix"] + f"{page_index:08d}.json")
                self._page_index = page_index
            if shard_index > len(self._page["shards"]):
                raise ValueError("Cost Details read cursor is outside its input page.")
            if shard_index == len(self._page["shards"]):
                chunk = CostDetailsChunk(
                    _read_cursor(self._identity, page_index + 1, 0, rows, shards), progress, self._renew,
                )
                try:
                    yield chunk
                finally:
                    chunk._closed = True
                return
            shard = self._page["shards"][shard_index]
            with self._store.open_parquet(shard["blob"], self._renew) as file:
                chunk = CostDetailsChunk(
                    _read_cursor(self._identity, page_index, shard_index + 1, rows + shard["rows"], shards + 1),
                    (shards + 1) / max(1, snapshot["shardCount"]), self._renew,
                    file=file, rows=shard["rows"],
                )
                try:
                    yield chunk
                    if not chunk._consumed:
                        raise RuntimeError("Fully consume the Cost Details chunk before checkpointing its cursor.")
                finally:
                    chunk._closed = True
        finally:
            self._reading = False


class ReaderLease:
    """Renew before another bounded read; a lost lease aborts the caller."""
    def __init__(self, lease) -> None:
        self.lease = lease
        self.renewed_at = monotonic()

    def renew(self) -> None:
        if monotonic() - self.renewed_at >= 15:
            self.lease.renew()
            self.renewed_at = monotonic()


class CostDetailsStore:
    def __init__(self) -> None:
        self._cached_container = None

    def container(self):
        if self._cached_container is None:
            container = blob_service_client().get_container_client(settings.cost_details_blob_container_name())
            try:
                container.create_container()
            except ResourceExistsError:
                pass
            self._cached_container = container
        return self._cached_container

    def get_json(self, name: str) -> dict | None:
        try:
            return json.loads(self.container().get_blob_client(name).download_blob().readall())
        except ResourceNotFoundError:
            return None

    def put_json(self, name: str, payload: dict) -> None:
        self.container().get_blob_client(name).upload_blob(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(),
            overwrite=True, content_settings=ContentSettings(content_type="application/json"),
        )

    def commit_conversion(self, name: str, payload: dict) -> dict:
        return self.commit_json(name, payload)

    def commit_json(self, name: str, payload: dict) -> dict:
        try:
            self.container().get_blob_client(name).upload_blob(
                json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(),
                overwrite=False, content_settings=ContentSettings(content_type="application/json"),
            )
        except ResourceExistsError:
            saved = self.get_json(name)
            if saved is None:
                raise ValueError("The committed Cost Details JSON disappeared.")
            return saved
        return payload

    def read_current(self) -> tuple[dict | None, str | None]:
        try:
            download = self.container().get_blob_client(CURRENT).download_blob()
            return json.loads(download.readall()), download.properties.etag
        except ResourceNotFoundError:
            return None, None

    def committed_snapshots(self) -> dict:
        root, _ = self.read_current()
        if root is None:
            return {}
        if root.get("schemaVersion") != SCHEMA_VERSION or root.get("metric", "AmortizedCost") != "AmortizedCost":
            raise ValueError("Cost Details reads require committed AmortizedCost snapshots.")
        return root["snapshots"]

    @contextmanager
    def open_reader(self):
        with CostDetailsSnapshotRead(self) as read:
            yield read

    def commit_current(self, payload: dict, etag: str | None) -> None:
        options = {"etag": etag, "match_condition": MatchConditions.IfNotModified} if etag else {}
        self.container().get_blob_client(CURRENT).upload_blob(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(),
            overwrite=etag is not None, content_settings=ContentSettings(content_type="application/json"),
            **options,
        )

    def json_page(self, prefix: str, cursor: str | None = None) -> dict:
        pages = self.container().list_blobs(name_starts_with=prefix, results_per_page=100).by_page(
            continuation_token=cursor,
        )
        page = next(pages, [])
        records = [self.get_json(blob.name) for blob in page if blob.name.endswith(".json")]
        return {"records": records, "cursor": pages.continuation_token}

    @contextmanager
    def pin_snapshot(self, manifest: str):
        """A storage-level reader pin; renew the lease during reads longer than 60s."""
        blob = self.container().get_blob_client(manifest)
        lease = blob.acquire_lease(lease_duration=60)
        try:
            yield lease
        finally:
            lease.release()

    def retire_step(self, prefix: str) -> dict:
        """Remove the reader entry point before deleting an unpublished generation."""
        if not prefix.startswith(PREFIX + "runs/") or not prefix.endswith("/"):
            raise ValueError("Invalid Cost Details retired generation prefix.")
        state = self.get_json(CURRENT) or {}
        if any(entry["prefix"] == prefix for entry in state.get("snapshots", {}).values()):
            raise ValueError("Cannot delete a published Cost Details generation.")
        manifest = self.container().get_blob_client(prefix + "manifest.json")
        try:
            lease = manifest.acquire_lease(lease_duration=60)
        except ResourceNotFoundError:
            pass
        except HttpResponseError as exc:
            if exc.error_code in {"LeaseAlreadyPresent", "LeaseIsBreakingAndCannotBeAcquired"}:
                return {"deleted": 0, "done": False, "readerPending": True}
            raise
        else:
            # Deleting under the lease prevents a new reader from entering.
            manifest.delete_blob(lease=lease)
        return self.delete_step(prefix)

    def expire_staging_step(self, generation: str, cursor: dict | None = None, *,
                            flush: bool = False, source_id: str | None = None) -> dict:
        state = self.get_json(CURRENT) or {}
        published = [entry["prefix"] for entry in state.get("snapshots", {}).values()]
        protected = list(published)
        protected += [entry["prefix"] for entry in state.get("retired", [])]
        protected.append(f"{PREFIX}runs/{generation}/")
        phase = cursor["phase"] if cursor else "runs"
        pages = self.container().list_blobs(
            name_starts_with=PREFIX + phase + "/", results_per_page=100, include=["uncommittedblobs"],
        ).by_page(continuation_token=cursor.get("token") if cursor else None)
        page = next(pages, [])
        cutoff = datetime.now(timezone.utc) - timedelta(hours=48)
        names = []
        for blob in page:
            if not flush and blob.last_modified >= cutoff:
                continue
            if source_id is not None and (
                phase == "plans" or blob.name.removeprefix(PREFIX + "runs/").split("/")[1:2] != [source_id]
            ):
                continue
            if phase == "plans":
                if blob.name != f"{PREFIX}plans/{generation}.json":
                    names.append(blob.name)
            elif not any(blob.name.startswith(prefix) for prefix in protected):
                names.append(blob.name)
            elif not flush and not blob.name.startswith(f"{PREFIX}runs/{generation}/") and any(
                blob.name.startswith(prefix + suffix) for prefix in published
                for suffix in ("raw/", "private/", "chunks/")
            ):
                names.append(blob.name)
        if names:
            self.container().delete_blobs(*names)
        token = pages.continuation_token
        following = {"phase": phase, "token": token} if token else (
            {"phase": "plans", "token": None} if phase == "runs" else None
        )
        return {"deleted": len(names), "cursor": following}

    @staticmethod
    def _block_id(offset: int) -> str:
        return base64.b64encode(f"{offset:020d}".encode()).decode()

    def stage_range(self, name: str, offset: int, data: bytes, total: int, block_bytes: int) -> None:
        blob = self.container().get_blob_client(name)
        blob.stage_block(self._block_id(offset), data, length=len(data))
        if offset + len(data) == total:
            blob.commit_block_list([self._block_id(start) for start in range(0, total, block_bytes)])
            if blob.get_blob_properties().size != total:
                raise ValueError("Staged Cost Details blob size does not match the report manifest.")

    def physical_lines(self, name: str, offset: int, total: int):
        blob = self.container().get_blob_client(name)
        buffer = b""
        consumed = offset
        while offset < total:
            length = min(READ_BYTES, total - offset)
            chunk = blob.download_blob(offset=offset, length=length, max_concurrency=1).readall()
            if len(chunk) != length:
                raise ValueError("Truncated staged Cost Details source.")
            offset += length
            pieces = (buffer + chunk).split(b"\n")
            buffer = pieces.pop()
            for piece in pieces:
                line = piece + b"\n"
                consumed += len(line)
                yield consumed, line
            if len(buffer) > 8 * 1024 * 1024:
                raise ValueError("Cost Details CSV physical line exceeds the 8 MiB preview limit.")
        if buffer:
            yield consumed + len(buffer), buffer

    def put_parquet(self, name: str, data: bytes) -> None:
        self.container().get_blob_client(name).upload_blob(
            data, overwrite=True,
            content_settings=ContentSettings(content_type="application/vnd.apache.parquet"),
        )

    def put_parquet_file(self, name: str, stream: BinaryIO, *,
                         renew: Callable[[], None] | None = None) -> int:
        """Upload a finalized file with bounded buffers, including small single puts."""
        size = stream.seek(0, 2)
        stream.seek(0)
        blob = self.container().get_blob_client(name)
        if size <= READ_BYTES:
            if renew is not None:
                renew()
            data = stream.read(size)
            if len(data) != size:
                raise ValueError("Truncated local Cost Details Parquet file.")
            blob.upload_blob(
                data, overwrite=True,
                content_settings=ContentSettings(content_type="application/vnd.apache.parquet"),
            )
            return size
        blocks = []
        for offset in range(0, size, READ_BYTES):
            if renew is not None:
                renew()
            data = stream.read(min(READ_BYTES, size - offset))
            if len(data) != min(READ_BYTES, size - offset):
                raise ValueError("Truncated local Cost Details Parquet file.")
            block = self._block_id(offset)
            blob.stage_block(block, data, length=len(data))
            blocks.append(block)
        if renew is not None:
            renew()
        blob.commit_block_list(
            blocks, content_settings=ContentSettings(content_type="application/vnd.apache.parquet"),
        )
        return size

    @contextmanager
    def open_parquet(self, name: str, renew):
        """Spool one immutable shard with bounded network buffers, not readall RAM."""
        import pyarrow.parquet as pq

        blob = self.container().get_blob_client(name)
        properties = blob.get_blob_properties()
        with TemporaryFile() as stream:
            for offset in range(0, properties.size, PARQUET_READ_BYTES):
                renew()
                length = min(PARQUET_READ_BYTES, properties.size - offset)
                data = blob.download_blob(
                    offset=offset, length=length, max_concurrency=1,
                    etag=properties.etag, match_condition=MatchConditions.IfNotModified,
                ).readall()
                renew()
                if len(data) != length:
                    raise ValueError("Truncated Cost Details Parquet shard.")
                stream.write(data)
            stream.seek(0)
            yield pq.ParquetFile(stream)

    def json_records(self, prefix: str):
        for blob in self.container().list_blobs(name_starts_with=prefix):
            if blob.name.endswith(".json"):
                yield self.get_json(blob.name)

    def delete_step(self, prefix: str) -> dict:
        if not prefix.startswith(PREFIX):
            raise ValueError("Cost Details cleanup is outside its storage namespace.")
        names = [blob.name for blob in islice(
            self.container().list_blobs(name_starts_with=prefix, include=["uncommittedblobs"]), 100,
        )]
        if names:
            self.container().delete_blobs(*names)
        return {"deleted": len(names), "done": not names}
