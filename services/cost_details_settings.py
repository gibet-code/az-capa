"""Billing source settings: live discovery merged with config and committed inputs."""
from __future__ import annotations

from datetime import datetime, timezone

from azure.core.exceptions import AzureError

from clients.billing import BillingClient, canonical_source
from core import settings
from storage.cost_details_config_store import CostDetailsConfigConflictError, CostDetailsConfigStore
from storage.cost_details_store import CURRENT, CostDetailsStore


class SettingsError(Exception):
    def __init__(self, code: str, message: str, status: int = 503):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


class CostDetailsSettingsService:
    def __init__(self, store=None, retained_store=None, billing=None):
        self._store = store or CostDetailsConfigStore()
        self._retained = retained_store or CostDetailsStore()
        self._billing = billing

    @staticmethod
    def _source(source: dict) -> dict:
        normalized = canonical_source(source["scope"], source["agreementType"],
                                      accountName=source.get("accountName"), displayName=source.get("displayName"),
                                      displayId=source.get("displayId"))
        if source.get("sourceId", normalized["sourceId"]) != normalized["sourceId"]:
            raise ValueError("Source identity does not match its canonical billing scope.")
        return normalized

    def _known(self) -> tuple[dict, dict, dict]:
        try:
            state = self._store.get()
            current = self._retained.get_json(CURRENT)
            if current is None:
                current = {}
            if not isinstance(state, dict) or not isinstance(current, dict):
                raise ValueError("Invalid source settings state")
            snapshots = current.get("snapshots", {})
            if not isinstance(snapshots, dict):
                raise ValueError("Invalid committed source snapshots")
            sources, data = {}, {}
            for entry in snapshots.values():
                source = self._source(entry["source"])
                source_id = source["sourceId"]
                sources[source_id] = source
                coverage = data.setdefault(source_id, {
                    "hasData": True, "coverage": [], "lastUpdated": None, "parquetBytes": 0,
                })
                size = entry.get("parquetBytes")
                if size is not None and (type(size) is not int or size < 0):
                    raise ValueError("Invalid committed Parquet byte count")
                coverage["parquetBytes"] = (
                    coverage["parquetBytes"] + size
                    if coverage["parquetBytes"] is not None and size is not None else None
                )
                interval = {"start": entry["start"], "end": entry["end"]}
                if interval not in coverage["coverage"]:
                    coverage["coverage"].append(interval)
                updated = entry.get("updatedAt") or entry.get("committedAt") or current.get("updatedAt")
                if updated and (not coverage["lastUpdated"] or updated > coverage["lastUpdated"]):
                    coverage["lastUpdated"] = updated
            for raw in state["sources"]:
                source = self._source(raw)
                sources[source["sourceId"]] = source
            for value in data.values():
                value["coverage"].sort(key=lambda interval: interval["start"])
            return state, sources, data
        except (AzureError, KeyError, TypeError, ValueError) as exc:
            raise SettingsError("settings_unavailable", "Billing source settings could not be read.") from exc

    def get_settings(self) -> dict:
        state, known, retained = self._known()
        billing = self._billing or BillingClient()
        try:
            discovered = billing.discover()
        except Exception as exc:
            raise SettingsError("discovery_unavailable", "Azure billing discovery could not be completed.") from exc
        live = {source["sourceId"]: source for source in discovered["sources"]}
        enabled = {source["sourceId"] for source in state["sources"]}
        issues = list(discovered["discovery"]["issues"])
        for source_id, source in known.items():
            if source_id not in live:
                access, issue = billing.check_access(source)
                live[source_id] = {**source, "access": access}
                if issue:
                    issues.append(issue)
        result = []
        for source_id, source in live.items():
            result.append({**source, "enabled": source_id in enabled,
                           "data": retained.get(source_id, {
                               "hasData": False, "coverage": [], "lastUpdated": None, "parquetBytes": 0,
                           })})
        return {
            "revision": state["revision"], "identity": discovered["identity"],
            "policy": {"metric": "AmortizedCost",
                       "retentionMonths": settings.cost_details_retention_months(),
                       "finalizationDay": settings.cost_details_finalization_day()},
            "discovery": {"status": "partial" if issues else discovered["discovery"]["status"],
                          "issues": issues},
            "sources": sorted(result, key=lambda source: (source["accountName"], source["displayName"])),
        }

    def validate_flush_source(self, source_id: str) -> dict:
        _, known, _ = self._known()
        if source_id not in known:
            raise SettingsError("unknown_source", "Unknown billing source.", 404)
        return known[source_id]

    def update(self, source_id: str, enabled: bool, expected_revision: int, updated_by: dict) -> dict:
        if not isinstance(source_id, str) or not source_id.strip() or type(enabled) is not bool or (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise SettingsError("invalid_body", "sourceId, enabled and expectedRevision are required.", 400)
        state, known, _ = self._known()
        if state["revision"] != expected_revision:
            raise SettingsError("stale_revision", "Settings changed. Reload before saving.", 409)
        if enabled:
            billing = self._billing or BillingClient()
            try:
                discovered = billing.discover()
            except Exception as exc:
                raise SettingsError("discovery_unavailable", "Azure billing discovery could not be completed.") from exc
            source = next((item for item in discovered["sources"] if item["sourceId"] == source_id), None)
            if source is None:
                if source_id in known:
                    raise SettingsError("source_not_readable", "Rediscover this billing source before enabling.", 409)
                raise SettingsError("unknown_source", "Unknown billing source.", 404)
            if source["access"]["status"] == "denied":
                raise SettingsError("source_not_readable", "Azure denied read access to this billing source.", 409)
            try:
                source = self._source(source)
            except (KeyError, TypeError, ValueError) as exc:
                raise SettingsError("invalid_source", "Azure returned an invalid billing source.", 400) from exc
            for existing in state["sources"]:
                other = self._source(existing)
                if source["sourceId"] == other["sourceId"]:
                    continue
                scope, other_scope = source["scope"].lower(), other["scope"].lower()
                if scope.startswith(other_scope + "/") or other_scope.startswith(scope + "/"):
                    raise SettingsError("overlapping_source", "Overlapping billing scopes cannot be enabled together.", 400)
        else:
            source = known.get(source_id)
            if source is None:
                raise SettingsError("unknown_source", "Unknown billing source.", 404)
        try:
            return self._store.patch(source, enabled=enabled, expected_revision=expected_revision,
                                     updated_by=updated_by, updated_at=datetime.now(timezone.utc))
        except CostDetailsConfigConflictError as exc:
            raise SettingsError("stale_revision", str(exc), 409) from exc
        except AzureError as exc:
            raise SettingsError("settings_unavailable", "Billing source settings could not be saved.") from exc


service = CostDetailsSettingsService()
