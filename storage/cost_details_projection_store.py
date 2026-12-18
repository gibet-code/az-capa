"""Atomic projected generations and reader-safe, reference-aware retirement."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from itertools import islice

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.storage.blob import ContentSettings

from .cost_details_store import CostDetailsSnapshotRead, CostDetailsStore

PREFIX = "cost-details-projection/"
CURRENT = PREFIX + "current.json"


class CostDetailsProjectionStore(CostDetailsStore):
    """Shares private Blob transport and pins with acquisition, not its lifecycle."""
    def read_checkpoint(self, name: str) -> dict | None:
        state = self.get_json(name)
        if state and "building" in state and "inputCursor" not in state:
            contribution = state["building"]
            state["inputCursor"] = CostDetailsSnapshotRead.legacy_cursor(
                contribution["input"], page=state.pop("sourcePage"), shard=state.pop("sourceShard"),
                rows=contribution["rows"], shards=state.pop("inputShards"),
            )
        return state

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

    def exists(self, name: str) -> bool:
        return self.container().get_blob_client(name).exists()

    def shard_available(self, shard: dict) -> bool:
        try:
            properties = self.container().get_blob_client(shard["blob"]).get_blob_properties()
        except ResourceNotFoundError:
            return False
        return properties.size == shard["bytes"]

    def delete_step(self, prefix: str) -> dict:
        if not prefix.startswith(PREFIX + "runs/") or not prefix.endswith("/"):
            raise ValueError("Projection cleanup is outside its generation namespace.")
        names = [blob.name for blob in islice(self.container().list_blobs(
            name_starts_with=prefix, include=["uncommittedblobs"],
        ), 100)]
        if names:
            self.container().delete_blobs(*names)
        return {"deleted": len(names), "done": not names}

    def retire_step(self, retired: dict, protected: list[dict]) -> dict:
        """Unlink the generation entry point before reclaiming unshared contributions."""
        if (not retired["manifest"].startswith(PREFIX + "runs/")
                or not retired["manifest"].endswith("/manifest.json")):
            raise ValueError("Invalid retired projection entry point.")
        if any(item["manifest"] == retired["manifest"] for item in protected):
            raise ValueError("Cannot retire a protected projection generation.")
        manifest = self.container().get_blob_client(retired["manifest"])
        try:
            lease = manifest.acquire_lease(lease_duration=60)
        except ResourceNotFoundError:
            pass
        except HttpResponseError as exc:
            if exc.error_code in {"LeaseAlreadyPresent", "LeaseIsBreakingAndCannotBeAcquired"}:
                return {"done": False, "readerPending": True}
            raise
        else:
            manifest.delete_blob(lease=lease)
        protected_prefixes = {
            entry["prefix"] for dataset in protected for entry in dataset["contributions"].values()
        }
        # A reused contribution can outlive the generation that first wrote it.
        prefixes = sorted({entry["prefix"] for entry in retired["contributions"].values()})
        if not prefixes:
            return {"done": True}
        prefix = prefixes[0]
        result = {"done": True} if prefix in protected_prefixes else self.delete_step(prefix)
        return {"done": False, "releasedPrefix": prefix if result["done"] else None}

    def expire_staging_step(self, generation: str, cursor: str | None = None, *,
                            flush_before: str | None = None) -> dict:
        state, _ = self.read_current()
        if not state or state["generation"] != generation:
            raise ValueError("Stale projection writer; a newer operation owns cleanup.")
        datasets = ([state["dataset"]] if state.get("dataset") else []) + state.get("retired", [])
        protected = {item["manifest"] for item in datasets}
        prefixes = [entry["prefix"] for item in datasets for entry in item["contributions"].values()]
        prefixes.append(f"{PREFIX}runs/{state['generation']}/")
        pages = self.container().list_blobs(
            name_starts_with=PREFIX + "runs/", results_per_page=100, include=["uncommittedblobs"],
        ).by_page(continuation_token=cursor)
        cutoff = (datetime.fromisoformat(flush_before) if flush_before
                  else datetime.now(timezone.utc) - timedelta(hours=48))
        names = [blob.name for blob in next(pages, [])
                 if blob.name not in protected and not any(blob.name.startswith(prefix) for prefix in prefixes)
                 and blob.last_modified < cutoff]
        if names:
            self.container().delete_blobs(*names)
        return {"cursor": pages.continuation_token, "deleted": len(names)}
