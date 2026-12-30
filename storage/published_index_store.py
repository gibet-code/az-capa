"""Data published entry by entry through one small index: price sheets, VM prices and VM meters."""
from __future__ import annotations

import json

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import ContentSettings

from .cost_details_store import CostDetailsStore

_COMMIT_ATTEMPTS = 20


class PublishedIndexStore(CostDetailsStore):
    INDEX: str
    VERSION: int
    ENTRIES: str

    def read_current(self) -> tuple[dict, str | None]:
        """Published entries. Data stored in another format is dropped and collected again."""
        empty = {"schemaVersion": self.VERSION, self.ENTRIES: {}}
        try:
            download = self.container().get_blob_client(self.INDEX).download_blob()
        except ResourceNotFoundError:
            return empty, None
        state = json.loads(download.readall())
        return state if state.get("schemaVersion") == self.VERSION else empty, download.properties.etag

    def commit_current(self, payload: dict, etag: str | None) -> None:
        options = {"etag": etag, "match_condition": MatchConditions.IfNotModified} if etag else {}
        self.container().get_blob_client(self.INDEX).upload_blob(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(),
            overwrite=etag is not None, content_settings=ContentSettings(content_type="application/json"),
            **options,
        )

    def entries(self) -> dict[str, dict]:
        return self.read_current()[0][self.ENTRIES]

    def commit_entry(self, key: str, entry: dict) -> None:
        """Publish one entry. Others can be published at the same time."""
        for attempt in range(_COMMIT_ATTEMPTS):
            state, etag = self.read_current()
            state[self.ENTRIES][key] = entry
            try:
                return self.commit_current(state, etag)
            except (ResourceExistsError, ResourceModifiedError):
                if attempt == _COMMIT_ATTEMPTS - 1:
                    raise

    def clear(self) -> None:
        state, etag = self.read_current()
        state[self.ENTRIES] = {}
        self.commit_current(state, etag)

    def delete_unused(self, prefix: str, used: set[str]) -> None:
        cursor = None
        while True:
            pages = self.container().list_blobs(name_starts_with=prefix, results_per_page=100).by_page(
                continuation_token=cursor,
            )
            names = [blob.name for blob in next(pages, []) if blob.name not in used and blob.name != self.INDEX]
            if names:
                self.container().delete_blobs(*names)
            cursor = pages.continuation_token
            if not cursor:
                return
