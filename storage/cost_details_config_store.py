"""Independent Cost Details source settings with transactional revision/audit."""
from __future__ import annotations

import json
from datetime import datetime

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.data.tables import UpdateMode

from core import settings
from .table import LazyTableClient, table_service_client

_PARTITION = "cost_details_sources"
_REVISION = "!revision"


class CostDetailsConfigConflictError(ValueError):
    pass


class CostDetailsConfigStore:
    def __init__(self, table_name=settings.scheduler_config_table_name):
        self._table = LazyTableClient(table_name, table_service_client)

    def _state(self):
        table = self._table()

        def revision_row():
            try:
                return table.get_entity(_PARTITION, _REVISION)
            except ResourceNotFoundError:
                return None

        # A partition query may span pages. Fence it with the transactional
        # revision so a concurrent toggle cannot produce a mixed source set.
        for _ in range(3):
            before = revision_row()
            entities = list(table.query_entities(f"PartitionKey eq '{_PARTITION}'"))
            after = revision_row()
            if (before.metadata["etag"] if before else None) != (
                after.metadata["etag"] if after else None
            ):
                continue
            sources = [json.loads(row["Source"]) for row in entities if row["RowKey"] != _REVISION]
            return after, sources
        raise CostDetailsConfigConflictError("Settings changed. Reload before saving.")

    def get(self) -> dict:
        revision, sources = self._state()
        return {"revision": int(revision["Revision"]) if revision else 0, "sources": sources,
                "updatedAt": revision.get("UpdatedAt") if revision else None}

    def enabled_sources(self) -> list[dict]:
        return self.get()["sources"]

    def read(self) -> dict:
        return self.get()

    def patch(self, source: dict, *, enabled: bool, expected_revision: int,
              updated_by: dict, updated_at: datetime) -> dict:
        revision, sources = self._state()
        current = int(revision["Revision"]) if revision else 0
        if type(expected_revision) is not int or expected_revision != current:
            raise CostDetailsConfigConflictError("Settings changed. Reload before saving.")
        entity = {
            "PartitionKey": _PARTITION, "RowKey": _REVISION, "Revision": current + 1,
            "UpdatedAt": updated_at, "UpdatedBy": json.dumps(updated_by, separators=(",", ":")),
            "SourceId": source["sourceId"], "Enabled": enabled,
        }
        operations = [
            ("update", entity, {"mode": UpdateMode.REPLACE, "etag": revision.metadata["etag"],
                                "match_condition": MatchConditions.IfNotModified})
            if revision else ("create", entity)
        ]
        if enabled:
            operations.append(("upsert", {
                "PartitionKey": _PARTITION, "RowKey": source["sourceId"],
                "Source": json.dumps(source, separators=(",", ":")),
            }, {"mode": UpdateMode.REPLACE}))
        elif any(item["sourceId"] == source["sourceId"] for item in sources):
            operations.append(("delete", {"PartitionKey": _PARTITION, "RowKey": source["sourceId"]}))
        try:
            self._table().submit_transaction(operations)
        except HttpResponseError as exc:
            if exc.status_code in (404, 409, 412):
                raise CostDetailsConfigConflictError("Settings changed. Reload before saving.") from exc
            raise
        return {"revision": current + 1, "sourceId": source["sourceId"],
                "enabled": enabled, "updatedAt": updated_at.isoformat()}


def enabled_sources() -> list[dict]:
    return CostDetailsConfigStore().enabled_sources()
