"""Private report receipts, staged bytes and immutable Parquet snapshot manifests."""
from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import islice

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import ContentSettings

from core import settings
from .blob import blob_service_client

PREFIX = "cost-details-preview/"
CURRENT = PREFIX + "current.json"
SCHEMA_VERSION = 2
READ_BYTES = 2 * 1024 * 1024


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

    def read_current(self) -> tuple[dict | None, str | None]:
        try:
            download = self.container().get_blob_client(CURRENT).download_blob()
            return json.loads(download.readall()), download.properties.etag
        except ResourceNotFoundError:
            return None, None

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
