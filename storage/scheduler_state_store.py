"""Azure Table persistence for data-collection scheduler run state.

One row per pipeline scope records whether a run is active and when it last
dispatched. The claim primitive is atomic (insert-if-absent / ETag-if-unchanged)
so two concurrent callers cannot both start the same scope.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
from azure.data.tables import UpdateMode

from core import settings
from .table import LazyTableClient, table_service_client

_STATE_PK = "state"
_OPERATION_PK = "operation"
_MARKER_PK = "dispatcher"
_MARKER_RK = "marker"


def _drop_none(entity: dict[str, Any]) -> dict[str, Any]:
    # Table Storage cannot store None; omitting a property under REPLACE clears it.
    return {key: value for key, value in entity.items() if value is not None}


class SchedulerStateStore:
    def __init__(self, table_name: Callable[[], str] = settings.scheduler_run_state_table_name) -> None:
        self._table_name = table_name
        self._table = LazyTableClient(table_name, table_service_client)

    @staticmethod
    def _row_to_state(entity) -> dict[str, Any]:
        return {
            "pipeline": entity["RowKey"],
            "scope": entity.get("Scope"),
            "activeInstanceId": entity.get("ActiveInstanceId"),
            "activeAction": entity.get("ActiveAction"),
            "lastDispatchedAt": entity.get("LastDispatchedAt"),
            "lastTrigger": entity.get("LastTrigger"),
            "lastOutcome": entity.get("LastOutcome"),
            "lastCompletedAt": entity.get("LastCompletedAt"),
        }

    def get(self, pipeline_id: str) -> dict[str, Any] | None:
        try:
            entity = self._table().get_entity(_STATE_PK, pipeline_id)
        except ResourceNotFoundError:
            return None
        return self._row_to_state(entity)

    def list(self) -> list[dict[str, Any]]:
        entities = self._table().query_entities(f"PartitionKey eq '{_STATE_PK}'")
        return [self._row_to_state(entity) for entity in entities]

    def try_claim(
        self,
        pipeline_id: str,
        scope: str,
        action: str,
        trigger: str,
        dispatched_at: datetime,
        instance_id: str,
    ) -> bool:
        """Atomically reserve the scope; return True only for the winning caller.

        Records the id the run is about to use, so the scope immediately reads
        busy, guarded by insert-if-absent (new row) or ETag-if-unchanged (idle
        existing row). Call ``release_claim`` if ``start_new`` fails.
        """
        table = self._table()
        try:
            entity = table.get_entity(_STATE_PK, pipeline_id)
        except ResourceNotFoundError:
            entity = None

        if entity is None:
            new_entity = _drop_none({
                "PartitionKey": _STATE_PK,
                "RowKey": pipeline_id,
                "Scope": scope,
                "ActiveInstanceId": instance_id,
                "ActiveAction": action,
                "LastDispatchedAt": dispatched_at,
                "LastTrigger": trigger,
            })
            try:
                table.create_entity(new_entity)
                return True
            except ResourceExistsError:
                return False

        if entity.get("ActiveInstanceId"):
            return False

        entity["Scope"] = scope
        entity["ActiveInstanceId"] = instance_id
        entity["ActiveAction"] = action
        entity["LastDispatchedAt"] = dispatched_at
        entity["LastTrigger"] = trigger
        try:
            table.update_entity(
                entity,
                mode=UpdateMode.REPLACE,
                etag=entity.metadata["etag"],
                match_condition=MatchConditions.IfNotModified,
            )
            return True
        except HttpResponseError as exc:
            if exc.status_code == 412:
                return False
            raise

    def release_claim(self, pipeline_id: str, instance_id: str, previous: dict[str, Any] | None = None) -> None:
        """Clear a claim whose run could not be started.

        The attempt counts as the last start, unless the ``previous`` state is given to put back.
        """
        self._clear_active(pipeline_id, instance_id, previous=previous)

    def close_run(self, pipeline_id: str, instance_id: str, outcome: str, completed_at: datetime) -> None:
        """Clear the active run and record its terminal outcome."""
        self._clear_active(pipeline_id, instance_id, outcome, completed_at)

    def _clear_active(
        self,
        pipeline_id: str,
        instance_id: str,
        outcome: str | None = None,
        completed_at: datetime | None = None,
        previous: dict[str, Any] | None = None,
    ) -> None:
        """Only the recorded run can be cleared, never a newer one."""
        try:
            entity = self._table().get_entity(_STATE_PK, pipeline_id)
        except ResourceNotFoundError:
            return
        if not instance_id or entity.get("ActiveInstanceId") != instance_id:
            return
        last_start = (
            (entity.get("LastDispatchedAt"), entity.get("LastTrigger")) if previous is None
            else (previous.get("lastDispatchedAt"), previous.get("lastTrigger"))
        )
        # ActiveInstanceId + ActiveAction intentionally omitted so REPLACE clears them.
        self._replace_if_unchanged(_drop_none({
            "PartitionKey": _STATE_PK,
            "RowKey": pipeline_id,
            "Scope": entity.get("Scope"),
            "LastDispatchedAt": last_start[0],
            "LastTrigger": last_start[1],
            "LastOutcome": outcome if outcome is not None else entity.get("LastOutcome"),
            "LastCompletedAt": completed_at if completed_at is not None else entity.get("LastCompletedAt"),
        }), etag=entity.metadata["etag"])

    def _replace_if_unchanged(self, entity, *, etag: str | None = None) -> bool:
        try:
            self._table().update_entity(
                entity, mode=UpdateMode.REPLACE,
                etag=etag if etag is not None else entity.metadata["etag"],
                match_condition=MatchConditions.IfNotModified,
            )
            return True
        except HttpResponseError as exc:
            if exc.status_code == 412:
                return False
            raise

    def get_operation(self, gate_key: str) -> dict[str, Any] | None:
        """Read a shared gate without including it in per-pipeline state lists."""
        try:
            entity = self._table().get_entity(_OPERATION_PK, gate_key)
        except ResourceNotFoundError:
            return None
        return {
            "pipeline": entity.get("Pipeline"),
            "activeInstanceId": entity.get("ActiveInstanceId"),
            "claimedAt": entity.get("ClaimedAt"),
        }

    def try_claim_operation(
        self, gate_key: str, pipeline_id: str, instance_id: str, claimed_at: datetime,
    ) -> bool:
        """Reserve a shared gate using insert-if-absent or an idle row's ETag."""
        table = self._table()
        try:
            entity = table.get_entity(_OPERATION_PK, gate_key)
        except ResourceNotFoundError:
            entity = None
        if entity is not None and entity.get("ActiveInstanceId"):
            return False
        new_entity = {
            "PartitionKey": _OPERATION_PK, "RowKey": gate_key,
            "Pipeline": pipeline_id, "ActiveInstanceId": instance_id,
            "ClaimedAt": claimed_at,
        }
        if entity is not None:
            return self._replace_if_unchanged(new_entity, etag=entity.metadata["etag"])
        try:
            table.create_entity(new_entity)
            return True
        except ResourceExistsError:
            return False

    def release_operation(self, gate_key: str, pipeline_id: str, instance_id: str) -> bool:
        """Only the currently recorded owner can release a gate, including recovery."""
        try:
            entity = self._table().get_entity(_OPERATION_PK, gate_key)
        except ResourceNotFoundError:
            return False
        if entity.get("Pipeline") != pipeline_id or entity.get("ActiveInstanceId") != instance_id:
            return False
        etag = entity.metadata["etag"]
        del entity["ActiveInstanceId"]
        return self._replace_if_unchanged(entity, etag=etag)

    def get_marker(self) -> dict[str, Any]:
        try:
            entity = self._table().get_entity(_MARKER_PK, _MARKER_RK)
        except ResourceNotFoundError:
            return {}
        return {"lastTickAt": entity.get("LastTickAt")}

    def record_tick(self, tick_at: datetime) -> None:
        entity = {"PartitionKey": _MARKER_PK, "RowKey": _MARKER_RK, "LastTickAt": tick_at}
        self._table().upsert_entity(entity, mode=UpdateMode.MERGE)
