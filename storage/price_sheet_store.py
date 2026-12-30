"""Private storage of price sheets, next to Cost Details in the same container.

The operation gate lets one run write or read at a time, so nothing needs a lock here and
every file that no published sheet uses can be deleted.
"""
from __future__ import annotations

import json
from io import RawIOBase

from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import ContentSettings

from .cost_details_store import CostDetailsStore

PREFIX = "price-sheet/"
CURRENT = PREFIX + "current.json"
SCHEMA_VERSION = 1
_KEPT = ("parquet/", "manifest.json")


class PriceSheetStore(CostDetailsStore):
    def read_current(self) -> tuple[dict, str | None]:
        """Published sheets. Data stored in another format is dropped and collected again."""
        try:
            download = self.container().get_blob_client(CURRENT).download_blob()
        except ResourceNotFoundError:
            return {"schemaVersion": SCHEMA_VERSION, "sheets": {}}, None
        state = json.loads(download.readall())
        if state.get("schemaVersion") != SCHEMA_VERSION:
            state = {"schemaVersion": SCHEMA_VERSION, "sheets": {}}
        return state, download.properties.etag

    def commit_current(self, payload: dict, etag: str | None) -> None:
        options = {"etag": etag, "match_condition": MatchConditions.IfNotModified} if etag else {}
        self.container().get_blob_client(CURRENT).upload_blob(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(),
            overwrite=etag is not None, content_settings=ContentSettings(content_type="application/json"),
            **options,
        )

    def open_blob(self, name: str) -> RawIOBase:
        return _BlobFile(self.container().get_blob_client(name))

    def sweep(self, cursor: str | None = None) -> str | None:
        """Delete one page of files no published sheet uses. Return where to continue."""
        state, _ = self.read_current()
        kept = tuple(sheet["prefix"] + name for sheet in state["sheets"].values() for name in _KEPT)
        pages = self.container().list_blobs(
            name_starts_with=PREFIX + "runs/", results_per_page=100, include=["uncommittedblobs"],
        ).by_page(continuation_token=cursor)
        names = [blob.name for blob in next(pages, []) if not blob.name.startswith(kept)]
        if names:
            self.container().delete_blobs(*names)
        return pages.continuation_token or None


class _BlobFile(RawIOBase):
    """A blob read by ranges, so that one file of a ZIP can be read without the others."""

    def __init__(self, blob) -> None:
        super().__init__()
        self._blob = blob
        properties = blob.get_blob_properties()
        self._size, self._etag = properties.size, properties.etag
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        self._position = max(0, offset + (0, self._position, self._size)[whence])
        return self._position

    def readinto(self, buffer) -> int:
        length = min(len(buffer), self._size - self._position)
        if length <= 0:
            return 0
        data = self._blob.download_blob(
            offset=self._position, length=length, max_concurrency=1,
            etag=self._etag, match_condition=MatchConditions.IfNotModified,
        ).readall()
        if len(data) != length:
            raise ValueError("Truncated price sheet archive.")
        buffer[:length] = data
        self._position += length
        return length
