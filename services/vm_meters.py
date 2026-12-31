"""Linux compute meter of each VM size and region, and the commitments Azure still sells for it."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone

from clients import retail_prices as client
from core import settings
from services.reference_data import fetch_locations
from storage.reference_data_store import LOCATIONS, store as reference_store
from storage.vm_meter_store import PREFIX, VmMeterStore

PIPELINE_ID = "vm_meters"
REFRESH_DAYS = 7
_MAX_PAGES = 200
_TERMS = {"1 Year": "1y", "3 Years": "3y"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _regions() -> dict:
    """Every Azure region: the application scope limits what is shown, not what is collected."""
    snapshot = reference_store.open_snapshot(LOCATIONS)
    # On a new installation, the location reference may not be collected yet.
    result = {"status": "ok", **snapshot} if snapshot else fetch_locations()
    if result["status"] in ("throttled", "transient"):
        return {"status": "throttled", "retryAfter": max(30, result["retryAfter"]),
                **({"noAnswer": True} if result["status"] == "transient" else {})}
    if result["status"] != "ok" or not result["values"]:
        return {"status": "error", "error": "The list of Azure regions is not available."}
    return {"status": "ok", "regions": sorted(result["values"])}


def reduce_items(items: Iterable[dict], region: str) -> list[list]:
    """Keep ``[size, meter ID, offers]`` of regular Linux compute prices."""
    rows = []
    for item in items:
        product = str(item.get("productName") or "").lower().replace(" ", "")
        meter = str(item.get("meterName") or "").lower()
        size, meter_id = str(item.get("armSkuName") or "").lower(), str(item.get("meterId") or "").lower()
        if (
            not size or not meter_id or not product
            or str(item.get("serviceName") or "").lower() != "virtual machines"
            or str(item.get("armRegionName") or "").lower() != region
            or item.get("unitOfMeasure") != "1 Hour" or item.get("tierMinimumUnits") != 0
            or "windows" in product or "cloudservices" in product or "spot" in meter or "low priority" in meter
        ):
            continue
        if item.get("type") == "Consumption":
            terms = [_TERMS.get(plan.get("term")) for plan in item.get("savingsPlan") or []]
            rows.append([size, meter_id, ["payg", *(f"sp{term}" for term in terms if term)]])
        elif item.get("type") == "Reservation" and item.get("reservationTerm") in _TERMS:
            rows.append([size, meter_id, [f"ri{_TERMS[item['reservationTerm']]}"]])
    return rows


def find_meters(rows: Iterable[list]) -> dict[str, dict]:
    """The only pay-as-you-go meter of each size. A size with several meters has none."""
    found: dict[str, dict[str, set]] = {}
    for size, meter_id, offers in rows:
        found.setdefault(size, {}).setdefault(meter_id, set()).update(offers)
    meters = {}
    for size, by_meter in found.items():
        payg = [meter_id for meter_id, offers in by_meter.items() if "payg" in offers]
        if len(payg) == 1:
            meters[size] = {"meterId": payg[0], "offers": sorted(by_meter[payg[0]] - {"payg"})}
        elif payg:
            meters[size] = {"meterId": None, "offers": []}
    return meters


class VmMetersPipeline:
    def __init__(self, store: VmMeterStore, *, regions: Callable[[], dict] = _regions) -> None:
        self.store = store
        self._regions = regions

    def resolve_plan(self, request: dict) -> dict:
        """Regions to read, oldest first: all when a user asks, otherwise those read a week ago."""
        listed = self._regions()
        if listed["status"] != "ok":
            return listed
        entries, today = self.store.entries(), _now().date()

        def collected(region: str) -> str:
            return entries.get(region, {}).get("collectedAt", "")

        due = [region for region in listed["regions"] if request.get("trigger") != "scheduled" or not collected(region)
               or (today - datetime.fromisoformat(collected(region)).date()).days >= REFRESH_DAYS]
        return {"status": "ok", "maxConcurrency": settings.vm_meters_max_concurrency(), "regions": sorted(due, key=lambda region: (collected(region), region))}

    def step(self, request: dict) -> dict:
        """Read one more page of a region, and publish the region after its last page."""
        region, run_id = request["region"], request["runId"]
        name = f"{PREFIX}pages/{region}.json"
        state = self.store.get_json(name)
        if not state or state["runId"] != run_id:
            state = {"runId": run_id, "pages": 0, "nextUrl": None, "rows": []}
        if not state["pages"] or state["nextUrl"]:
            if state["pages"] >= _MAX_PAGES:
                raise ValueError("The public price list has too many pages for one region.")
            page = client.fetch_vm_meters_page(region, state["nextUrl"])
            if page["status"] != "ok":
                return page
            if page["nextUrl"] and page["nextUrl"] == state["nextUrl"]:
                raise ValueError("The public price list repeated a page.")
            state = {**state, "pages": state["pages"] + 1, "nextUrl": page["nextUrl"],
                     "rows": state["rows"] + reduce_items(page["items"], region)}
            self.store.put_json(name, state)
            if state["nextUrl"]:
                return {"status": "ok", "done": False, "pages": state["pages"]}
        return self._publish(region, state)

    def _publish(self, region: str, state: dict) -> dict:
        sizes = find_meters(state["rows"])
        previous = self.store.entries().get(region)
        if not sizes and previous and previous["sizes"]:
            return {"status": "error", "error": "The public price list returned no VM size for this region."}
        blob = f"{PREFIX}regions/{region}/{state['runId']}.json"
        self.store.put_json(blob, {"sizes": sizes})
        self.store.commit_entry(region, {"collectedAt": _now().isoformat(), "sizes": len(sizes), "blob": blob})
        return {"status": "ok", "done": True, "sizes": len(sizes)}

    def cleanup(self, _request: dict) -> dict:
        self.store.delete_unused(PREFIX, {entry["blob"] for entry in self.store.entries().values()})
        return {}

    def flush(self, request: dict) -> dict:
        self.store.clear()
        return self.cleanup(request)

    def status(self, _request: dict) -> dict:
        entries = self.store.entries().values()
        dates = [entry["collectedAt"] for entry in entries]
        return {
            "hasData": bool(entries), "isRefreshEnabled": True, "lastUpdated": max(dates, default=None),
            "oldest": min(dates, default=None), "regionCount": len(entries),
            "sizeCount": sum(entry["sizes"] for entry in entries),
        }


pipeline = VmMetersPipeline(VmMeterStore())
