"""Billing sources shared by every collector that reads billing data."""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from azure.core.exceptions import AzureError

from clients.billing import BillingClient, canonical_source
from services import cost_details, price_sheet
from storage.billing_sources_store import BillingSourcesConflictError, BillingSourcesStore

# Each collector reports the data it holds, by source ID. The key names it in the API.
COLLECTORS: Mapping[str, Callable[[], dict[str, dict]]] = {
    "costDetails": lambda: cost_details.pipeline.source_data(),
    "priceSheet": lambda: price_sheet.pipeline.source_data(),
}
_ACCESS_WORKERS = 8


class BillingSourceError(Exception):
    def __init__(self, code: str, message: str, status: int = 503):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


def _normalized(source: dict) -> dict:
    normalized = canonical_source(source["scope"], source["agreementType"],
                                  accountName=source.get("accountName"), displayName=source.get("displayName"),
                                  displayId=source.get("displayId"))
    if source.get("sourceId", normalized["sourceId"]) != normalized["sourceId"]:
        raise ValueError("Source identity does not match its canonical billing scope.")
    return normalized


class BillingSourcesService:
    def __init__(self, store=None, collectors=COLLECTORS, billing=None):
        self._store = store or BillingSourcesStore()
        self._collectors = collectors
        self._billing = billing

    def _known(self) -> tuple[dict, dict, dict]:
        """Settings, then the sources that are enabled or still hold data, and that data."""
        try:
            state = self._store.get()
            sources: dict[str, dict] = {}
            data: dict[str, dict] = {}
            for collector, read in self._collectors.items():
                for entry in read().values():
                    source = _normalized(entry["source"])
                    sources[source["sourceId"]] = source
                    data.setdefault(source["sourceId"], {})[collector] = {
                        key: value for key, value in entry.items() if key != "source"
                    }
            for raw in state["sources"]:
                source = _normalized(raw)
                sources[source["sourceId"]] = source
            return state, sources, data
        except (AzureError, KeyError, TypeError, ValueError) as exc:
            raise BillingSourceError("settings_unavailable", "Billing sources could not be read.") from exc

    def _discover(self) -> dict:
        try:
            return (self._billing or BillingClient()).discover()
        except Exception as exc:
            raise BillingSourceError(
                "discovery_unavailable", "Azure billing discovery could not be completed.",
            ) from exc

    def enabled_count(self) -> int:
        return len(self._store.get()["sources"])

    def list(self) -> dict:
        """Discovered sources, plus those enabled or holding data that Azure no longer returns."""
        state, known, data = self._known()
        discovered = self._discover()
        live = {source["sourceId"]: source for source in discovered["sources"]}
        enabled = {source["sourceId"] for source in state["sources"]}
        issues = list(discovered["discovery"]["issues"])
        for source_id, source in known.items():
            if source_id not in live:
                access, issue = (self._billing or BillingClient()).check_access(source)
                live[source_id] = {**source, "access": access}
                if issue:
                    issues.append(issue)
        return {
            "revision": state["revision"], "identity": discovered["identity"],
            "discovery": {"status": "partial" if issues else discovered["discovery"]["status"],
                          "issues": issues},
            "sources": sorted(({
                **source, "enabled": source_id in enabled,
                "data": {collector: data.get(source_id, {}).get(collector) for collector in self._collectors},
            } for source_id, source in live.items()), key=lambda source: (source["accountName"], source["displayName"])),
        }

    def add_flush_warnings(self, targets: list[dict]) -> list[dict]:
        """Say which sources' data will not come back after a flush.

        A failed access check never prevents a flush, so it only leaves the warning out.
        """
        state, known, _ = self._known()
        enabled = {source["sourceId"] for source in state["sources"]}
        client = self._billing or BillingClient()

        def denied(target: dict) -> bool:
            try:
                return client.check_access(known[target["id"]])[0]["status"] == "denied"
            except Exception:  # noqa: BLE001 - the check is informative
                logging.warning("Billing access could not be checked before a flush.", exc_info=True)
                return False

        with ThreadPoolExecutor(max_workers=_ACCESS_WORKERS) as executor:
            for target, no_access in zip(targets, executor.map(denied, targets), strict=True):
                if no_access:
                    target["warning"] = "The app can no longer read this source: this data can't be collected again."
                elif target["id"] not in enabled:
                    target["warning"] = "Collection is off for this source: this data won't be collected again."
        return targets

    def update(self, source_id: str, enabled: bool, expected_revision: int, updated_by: dict) -> dict:
        if type(enabled) is not bool or type(expected_revision) is not int or expected_revision < 0:
            raise BillingSourceError("invalid_body", "enabled and expectedRevision are required.", 400)
        state, known, _ = self._known()
        if state["revision"] != expected_revision:
            raise BillingSourceError("stale_revision", "Settings changed. Reload before saving.", 409)
        if enabled:
            source = next((item for item in self._discover()["sources"] if item["sourceId"] == source_id), None)
            if source is None:
                if source_id in known:
                    raise BillingSourceError("source_not_readable", "Rediscover this billing source before enabling.", 409)
                raise BillingSourceError("unknown_source", "Unknown billing source.", 404)
            if source["access"]["status"] == "denied":
                raise BillingSourceError("source_not_readable", "Azure denied read access to this billing source.", 409)
            try:
                source = _normalized(source)
            except (KeyError, TypeError, ValueError) as exc:
                raise BillingSourceError("invalid_source", "Azure returned an invalid billing source.", 400) from exc
            for existing in state["sources"]:
                other = _normalized(existing)
                if source["sourceId"] == other["sourceId"]:
                    continue
                scope, other_scope = source["scope"].lower(), other["scope"].lower()
                if scope.startswith(other_scope + "/") or other_scope.startswith(scope + "/"):
                    raise BillingSourceError("overlapping_source", "Overlapping billing scopes cannot be enabled together.", 400)
        else:
            source = known.get(source_id)
            if source is None:
                raise BillingSourceError("unknown_source", "Unknown billing source.", 404)
        try:
            return self._store.patch(source, enabled=enabled, expected_revision=expected_revision,
                                     updated_by=updated_by, updated_at=datetime.now(timezone.utc))
        except BillingSourcesConflictError as exc:
            raise BillingSourceError("stale_revision", str(exc), 409) from exc
        except AzureError as exc:
            raise BillingSourceError("settings_unavailable", "Billing sources could not be saved.") from exc


service = BillingSourcesService()
