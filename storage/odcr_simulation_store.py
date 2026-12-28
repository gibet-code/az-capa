"""Temporary working data of ODCR simulations, one private folder per run."""
from __future__ import annotations

import json
import re

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import ContentSettings

from core import settings
from .blob import blob_service_client, decode_json, encode_json_gzip

_ID = re.compile(r"[0-9a-f]{32}")
_REQUEST, _STATUS, _EVIDENCE = "request.json", "status.json", "evidence.json.gz"


class SimulationDeletedError(RuntimeError):
    """The run was discarded while it was still working."""


class OdcrSimulationStore:
    def __init__(self) -> None:
        self._cached_container = None

    def _container(self):
        if self._cached_container is None:
            container = blob_service_client().get_container_client(settings.odcr_simulation_blob_container_name())
            try:
                container.create_container()
            except ResourceExistsError:
                pass
            self._cached_container = container
        return self._cached_container

    def _blob(self, simulation_id: str, name: str):
        if not _ID.fullmatch(simulation_id):
            raise ValueError("Invalid simulation ID.")
        return self._container().get_blob_client(f"{simulation_id}/{name}")

    def _read(self, simulation_id: str, name: str) -> dict | None:
        if not _ID.fullmatch(simulation_id):
            return None
        try:
            return decode_json(self._blob(simulation_id, name).download_blob().readall())
        except ResourceNotFoundError:
            return None

    def create(self, simulation_id: str, request: dict, status: dict) -> None:
        for name, payload in ((_STATUS, status), (_REQUEST, request)):
            self._blob(simulation_id, name).upload_blob(
                json.dumps(payload).encode(), overwrite=False,
                content_settings=ContentSettings(content_type="application/json"),
            )

    def read_request(self, simulation_id: str) -> dict | None:
        return self._read(simulation_id, _REQUEST)

    def read_status(self, simulation_id: str) -> dict | None:
        return self._read(simulation_id, _STATUS)

    def read_evidence(self, simulation_id: str) -> dict | None:
        return self._read(simulation_id, _EVIDENCE)

    def update_status(self, simulation_id: str, status: dict) -> None:
        """Replace the status only while the run exists; never recreate a deleted one."""
        try:
            self._blob(simulation_id, _STATUS).upload_blob(
                json.dumps(status).encode(), overwrite=True, match_condition=MatchConditions.IfPresent,
                content_settings=ContentSettings(content_type="application/json"),
            )
        except HttpResponseError as exc:
            if exc.status_code in (404, 412):
                raise SimulationDeletedError("The simulation was discarded.") from exc
            raise

    def complete(self, simulation_id: str, evidence: dict, status: dict) -> None:
        self._blob(simulation_id, _EVIDENCE).upload_blob(
            encode_json_gzip(evidence), overwrite=True,
            content_settings=ContentSettings(content_type="application/json", content_encoding="gzip"),
        )
        try:
            self.update_status(simulation_id, status)
        except SimulationDeletedError:
            self.delete(simulation_id)
            raise

    def delete(self, simulation_id: str) -> None:
        # The request goes first: without it, the run no longer exists for anyone.
        for name in (_REQUEST, _STATUS, _EVIDENCE):
            try:
                self._blob(simulation_id, name).delete_blob()
            except ResourceNotFoundError:
                pass
