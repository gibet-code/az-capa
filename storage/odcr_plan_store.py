"""Temporary working data of ODCR plans, one private folder per run."""
from __future__ import annotations

import json
import re
from datetime import datetime
from itertools import islice

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import ContentSettings

from core import settings
from .blob import blob_service_client, decode_json, encode_json_gzip

_ID = re.compile(r"[0-9a-f]{32}")
_REQUEST, _STATUS, _EVIDENCE = "request.json", "status.json", "evidence.json.gz"


class PlanDeletedError(RuntimeError):
    """The run was discarded while it was still working."""


class OdcrPlanStore:
    def __init__(self) -> None:
        self._cached_container = None

    def _container(self):
        if self._cached_container is None:
            container = blob_service_client().get_container_client(settings.odcr_plan_blob_container_name())
            try:
                container.create_container()
            except ResourceExistsError:
                pass
            self._cached_container = container
        return self._cached_container

    def _blob(self, plan_id: str, name: str):
        if not _ID.fullmatch(plan_id):
            raise ValueError("Invalid plan ID.")
        return self._container().get_blob_client(f"{plan_id}/{name}")

    def _read(self, plan_id: str, name: str) -> dict | None:
        if not _ID.fullmatch(plan_id):
            return None
        try:
            return decode_json(self._blob(plan_id, name).download_blob().readall())
        except ResourceNotFoundError:
            return None

    def create(self, plan_id: str, request: dict, status: dict) -> None:
        for name, payload in ((_STATUS, status), (_REQUEST, request)):
            self._blob(plan_id, name).upload_blob(
                json.dumps(payload).encode(), overwrite=False,
                content_settings=ContentSettings(content_type="application/json"),
            )

    def read_request(self, plan_id: str) -> dict | None:
        return self._read(plan_id, _REQUEST)

    def read_status(self, plan_id: str) -> dict | None:
        return self._read(plan_id, _STATUS)

    def read_evidence(self, plan_id: str) -> dict | None:
        return self._read(plan_id, _EVIDENCE)

    def update_status(self, plan_id: str, status: dict) -> None:
        """Replace the status only while the run exists; never recreate a deleted one."""
        try:
            self._blob(plan_id, _STATUS).upload_blob(
                json.dumps(status).encode(), overwrite=True, match_condition=MatchConditions.IfPresent,
                content_settings=ContentSettings(content_type="application/json"),
            )
        except HttpResponseError as exc:
            if exc.status_code in (404, 412):
                raise PlanDeletedError("The plan was discarded.") from exc
            raise

    def complete(self, plan_id: str, evidence: dict, status: dict) -> None:
        self._blob(plan_id, _EVIDENCE).upload_blob(
            encode_json_gzip(evidence), overwrite=True,
            content_settings=ContentSettings(content_type="application/json", content_encoding="gzip"),
        )
        try:
            self.update_status(plan_id, status)
        except PlanDeletedError:
            self.delete(plan_id)
            raise

    def delete(self, plan_id: str) -> None:
        # The request goes first: without it, the run no longer exists for anyone.
        for name in (_REQUEST, _STATUS, _EVIDENCE):
            try:
                self._blob(plan_id, name).delete_blob()
            except ResourceNotFoundError:
                pass

    def older_than(self, moment: datetime, limit: int) -> list[str]:
        """Plans whose first file, written when they started, is older than a moment."""
        started: dict[str, datetime] = {}
        for blob in self._container().list_blobs(name_starts_with=""):
            plan_id = blob.name.split("/")[0]
            if _ID.fullmatch(plan_id):
                started[plan_id] = min(started.get(plan_id, blob.last_modified), blob.last_modified)
        return list(islice((plan_id for plan_id, first in started.items() if first < moment), limit))
