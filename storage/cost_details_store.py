"""Private report receipts, staged bytes and immutable Parquet snapshot manifests."""
from __future__ import annotations

import base64
import json
from itertools import islice

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import ContentSettings

from core import settings
from .blob import blob_service_client

PREFIX = "cost-details-preview/"
CURRENT = PREFIX + "current.json"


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
            length = min(1024 * 1024, total - offset)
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
        names = [blob.name for blob in islice(self.container().list_blobs(name_starts_with=prefix), 100)]
        if names:
            self.container().delete_blobs(*names)
        return {"deleted": len(names), "done": not names}
