"""Lifecycle of ODCR plans: start, collect once, then answer from evidence."""
from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

import pyarrow as pa
import pyarrow.compute as pc

from clients import azure_monitor
from core import identity
from core.app_scope import ResolvedAppScope
from services.cost_details_projection_loader import CostDetailsProjectionLoader
from services.odcr_coverage_decisions import normalize_vm_resource_id, subscription_id_from_resource_id
from services.odcr_history import MATCH_COLUMNS, HistoryMatcher, compute_hours, open_window, pricing_bucket
from services.odcr_resource_inventory import VM, POOL
from services.odcr_plan import (
    MIN_OBSERVED_DAYS, SHARING, PlanResource, build_running_count, build_shopping_list,
    resources_needing_metrics,
)
from services.odcr_plan_inventory import load_selection
from services.odcr_plan_pricing import Billed, SizePrices
from services.vm_meter_reader import VmMeterReader
from services.vm_price_reader import VmPriceReader
from storage.odcr_plan_store import OdcrPlanStore, PlanDeletedError

LIFETIME = timedelta(hours=24)
# Change it with the content of the evidence. Older plans can't be read and must be created again.
_EVIDENCE_VERSION = 2
_DELETE_LIMIT = 100
_METRIC_WORKERS = 32
_COLUMNS = [
    "Date", "Quantity", "UnitOfMeasure", "CostInBillingCurrency", "BillingCurrency", "PricingModel", "Term",
    "VmSize", *MATCH_COLUMNS,
]
_RATE_COLUMNS = ["PricingCurrency", "ExchangeRate"]


class PlanError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


@dataclass(frozen=True)
class Owner:
    tenant_id: str
    object_id: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_resource_ids(payload: object) -> tuple[str, ...]:
    if not isinstance(payload, dict) or set(payload) != {"resourceIds"} or not isinstance(payload["resourceIds"], list):
        raise PlanError("invalid_request", "resourceIds is required.", 400)
    try:
        values = tuple(dict.fromkeys(normalize_vm_resource_id(value) for value in payload["resourceIds"]))
    except ValueError as exc:
        raise PlanError("invalid_request", str(exc), 400) from exc
    if not values:
        raise PlanError("invalid_request", "Select at least one resource.", 400)
    return values


def _size_key(resource: dict) -> tuple[str, str]:
    return resource["location"].lower(), (resource["size"] or "").lower()


class _ExchangeRates:
    """Latest rate of each source, from the price sheet currency to the bill's.

    Reservation rows are ignored: their rate can come from an earlier month.
    """

    def __init__(self) -> None:
        self._latest: dict[tuple[str, str, str], tuple[date, float]] = {}

    def add(self, source_id: str, records: pa.RecordBatch) -> None:
        rows = records.select(["BillingCurrency", "PricingCurrency", "Date", "ExchangeRate", "PricingModel"])
        rows = rows.filter(pc.and_kleene(
            pc.is_in(pc.utf8_lower(rows["PricingModel"]), value_set=pa.array(["ondemand", "savingsplan"])),
            pc.and_kleene(pc.greater(rows["ExchangeRate"], 0), pc.is_valid(rows["PricingCurrency"])),
        ))
        if not rows.num_rows:
            return
        groups = pa.Table.from_batches([rows]).group_by(["BillingCurrency", "PricingCurrency", "Date"]).aggregate(
            [("ExchangeRate", "max")])
        for row in groups.to_pylist():
            key = (source_id, row["PricingCurrency"].upper(), row["BillingCurrency"].upper())
            self._latest[key] = max(self._latest.get(key, (date.min, 0.0)), (row["Date"], row["ExchangeRate_max"]))

    def get(self, source_id: str, pricing: str, billing: str) -> float | None:
        if pricing.upper() == billing.upper():
            return 1.0
        return self._latest.get((source_id, pricing.upper(), billing.upper()), (None, None))[1]


class PlanService:
    def __init__(self, store: OdcrPlanStore | None = None, loader_factory=CostDetailsProjectionLoader,
                 prices: VmPriceReader | None = None, meters: VmMeterReader | None = None) -> None:
        self._store = store or OdcrPlanStore()
        self._loader_factory = loader_factory
        self._prices = prices or VmPriceReader()
        self._meters = meters or VmMeterReader()

    def create(self, token: str, owner: Owner, resource_ids: tuple[str, ...], scope: ResolvedAppScope) -> str:
        """Read the selection with the caller's token and save it. Nothing runs yet.

        A resource that is deleted, out of scope or not visible to the caller is
        reported as excluded, without telling these cases apart.
        """
        allowed = {value.lower() for value in scope.subscription_ids}
        in_scope = tuple(value for value in resource_ids if subscription_id_from_resource_id(value) in allowed)
        resources, mappings = load_selection(token, in_scope, scope.configured.locations) if in_scope else ([], [])
        not_found = sorted(set(resource_ids).difference(resource["id"] for resource in resources))
        plan_id, now = uuid.uuid4().hex, _now()
        self._store.create(plan_id, {
            "owner": {"tenantId": owner.tenant_id, "objectId": owner.object_id},
            "expiresAt": (now + LIFETIME).isoformat(),
            "resources": resources, "notFound": not_found, "zoneMappings": mappings,
        }, self._running("queued", "Starting"))
        return plan_id

    @staticmethod
    def _running(phase: str, label: str, complete: float | None = None) -> dict:
        """``complete`` is None while the phase can't be measured."""
        return {"status": "running", "progress": {"phase": phase, "complete": complete, "label": label}}

    def _request(self, plan_id: str, owner: Owner, *, allow_expired: bool = False) -> dict:
        request = self._store.read_request(plan_id)
        if (request is None or request["owner"] != {"tenantId": owner.tenant_id, "objectId": owner.object_id}
                or not allow_expired and datetime.fromisoformat(request["expiresAt"]) <= _now()):
            raise PlanError("plan_not_found", "This plan does not exist or has expired.", 404)
        return request

    def status(self, plan_id: str, owner: Owner) -> dict:
        request = self._request(plan_id, owner)
        status = self._store.read_status(plan_id)
        if status is None:
            raise PlanError("plan_not_found", "This plan does not exist or has expired.", 404)
        return {"planId": plan_id, **status, "expiresAt": request["expiresAt"]}

    def mark_stopped(self, plan_id: str) -> None:
        """The background job ended without reporting a result."""
        status = self._store.read_status(plan_id)
        if status and status["status"] == "running":
            self._fail(plan_id, "collection_failed", "The plan stopped unexpectedly. Try again.")

    def discard(self, plan_id: str, owner: Owner | None = None) -> bool:
        """Delete a plan, expired or not. Return whether its job was still running."""
        if owner is not None:
            self._request(plan_id, owner, allow_expired=True)
        status = self._store.read_status(plan_id)
        self._store.delete(plan_id)
        return status is not None and status["status"] == "running"

    def delete_expired(self) -> tuple[int, bool]:
        """Delete some expired plans. Return how many, and whether others may remain."""
        expired = self._store.older_than(_now() - LIFETIME, _DELETE_LIMIT)
        for plan_id in expired:
            self._store.delete(plan_id)
        return len(expired), len(expired) == _DELETE_LIMIT

    def _fail(self, plan_id: str, code: str, message: str) -> None:
        self._store.update_status(plan_id, {"status": "failed", "error": {"code": code, "message": message}})

    # ── Collection ──────────────────────────────────────────────────────────
    def collect(self, plan_id: str, *, today: date | None = None) -> str:
        """Gather billing and metric evidence once. Failures become a readable status."""
        request = self._store.read_request(plan_id)
        if request is None:
            return "discarded"
        try:
            self._store.update_status(plan_id, self._running("billing", "Reading billing data"))
            evidence, rates = self._billing(request["resources"], today or _now().date())
            evidence.update(self._read_prices(request["resources"], evidence["resources"], rates))
            self._metrics(plan_id, request["resources"], evidence)
            self._store.complete(plan_id, evidence, {"status": "ready"})
            return "ready"
        except PlanDeletedError:
            return "discarded"
        except PlanError as exc:
            self._fail(plan_id, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - reported through the status route
            logging.exception("ODCR plan collection failed")
            self._fail(plan_id, "collection_failed", str(exc))
        return "failed"

    def _billing(self, resources: list[dict], today: date) -> tuple[dict, _ExchangeRates]:
        matcher = HistoryMatcher(resources)
        by_id = {resource["id"]: resource for resource in resources}
        direct = pa.array([resource["id"] for resource in resources if resource["resourceType"] != POOL], pa.string())
        pools = pa.array(sorted({(resource["name"] or "").lower() for resource in resources
                                 if resource["resourceType"] == POOL}), pa.string())
        hours_for = lru_cache(maxsize=65536)(compute_hours)
        bucket_for = lru_cache(maxsize=1024)(pricing_bucket)
        instances: dict[str, dict[str, dict]] = {}
        loose: dict[str, dict[str, float]] = {}
        found: dict[str, dict] = {
            resource_id: {"billed": {}, "scaleSets": set(), "hoursIncomplete": False} for resource_id in by_id
        }
        rates = _ExchangeRates()
        with open_window(self._loader_factory(), today, [*_COLUMNS, *_RATE_COLUMNS]) as (_, window, complete, read):
            if read is None:
                raise PlanError("no_billing_data", "No billing data is available yet.", 409)
            if len(complete) < MIN_OBSERVED_DAYS:
                raise PlanError(
                    "incomplete_billing_data",
                    f"Only {len(complete)} of the last {window['days']} days have complete billing data from every "
                    f"billing source; {MIN_OBSERVED_DAYS} are required.", 409,
                )
            for batch in read.batches():
                source_id = batch.snapshot.source_id
                rates.add(source_id, batch.records)
                # Drop other resources before the per-row work, which dominates the cost.
                records = batch.records.filter(pc.or_kleene(
                    pc.is_in(batch.records.column("ResourceId"), value_set=direct),
                    pc.is_in(batch.records.column("AksPoolName"), value_set=pools),
                ))
                columns = records.to_pydict()
                for record in zip(*(columns[name] for name in _COLUMNS), strict=True):
                    day, quantity, unit, cost, currency, model, term, size, *evidence = record
                    match = matcher.match(*evidence)
                    if match.target is None:
                        continue
                    resource, entry = by_id[match.target], found[match.target]
                    hours = hours_for(quantity, unit)
                    if hours is None:
                        entry["hoursIncomplete"] = True
                        continue
                    day = day.isoformat()
                    if resource["resourceType"] == VM or match.instance:
                        key = None if resource["resourceType"] == VM else match.instance
                        per_day = instances.setdefault(match.target, {}).setdefault(day, {})
                        per_day[key] = per_day.get(key, 0.0) + hours
                    else:
                        per_day = loose.setdefault(match.target, {})
                        per_day[day] = per_day.get(day, 0.0) + hours
                    entry["scaleSets"].add(evidence[0])
                    bucket = bucket_for(model, term)
                    # A creation date after this day means another resource used the name before.
                    if (bucket != "Spot" and size and size == (resource["size"] or "").lower()
                            and not (resource["created"] and day < resource["created"])):
                        billed = entry["billed"].setdefault((source_id, currency, bucket), [0.0, 0.0])
                        billed[0] += cost
                        billed[1] += hours
            for resource_id, entry in found.items():
                per_day = {day: list(values.values()) for day, values in instances.get(resource_id, {}).items()}
                for day, hours in loose.get(resource_id, {}).items():
                    # Without instance names, assume as few instances as the hours allow.
                    if hours > 0:
                        per_day.setdefault(day, []).extend([24.0] * int(hours // 24) + [hours % 24])
                entry["hours"] = per_day
                entry["scaleSets"] = sorted(entry["scaleSets"])
                entry["billed"] = [[*key, *amounts] for key, amounts in sorted(entry["billed"].items())]
            return {"version": _EVIDENCE_VERSION, "window": window, "completeDates": complete, "resources": found}, rates

    def _read_prices(self, resources: list[dict], found: dict, rates: _ExchangeRates) -> dict:
        """Keep every price the plan can need, so that changing an option reads nothing."""
        sources: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for resource in resources:
            if billed := found[resource["id"]]["billed"]:
                sources.setdefault(_size_key(resource), set()).update((item[0], item[1]) for item in billed)
        regions = {location: location.replace(" ", "") for location, _ in sources}
        meters = self._meters.read({(size, regions[location]) for location, size in sources})
        by_size = {(location, size): meters.get(size, regions[location]) for location, size in sources}
        prices = self._prices.read(
            {source_id for keys in sources.values() for source_id, _ in keys},
            {meter.meter_id for meter in by_size.values() if meter},
        )

        def source_prices(meter_id: str, source_id: str, currency: str) -> dict | str:
            if source_id in prices.missing_sources:
                return "noPriceSheet"
            price = prices.get(source_id, meter_id)
            if price is None:
                return "noPrice"
            rate = rates.get(source_id, price.currency, currency)
            if rate is None:
                return "noExchangeRate"
            return {model: value * rate for model in ("payg", "ri1y", "ri3y", "sp1y", "sp3y")
                    if (value := getattr(price, model)) is not None}

        sizes = []
        for (location, size), keys in sorted(sources.items()):
            meter = by_size[location, size]
            entry = {"location": location, "size": size}
            if meter is None:
                entry["reason"] = "noPriceList" if regions[location] in meters.missing_regions else "noMeter"
            else:
                entry |= {"offers": sorted(meter.offers), "sources": [
                    [source_id, currency, source_prices(meter.meter_id, source_id, currency)]
                    for source_id, currency in sorted(keys)
                ]}
            sizes.append(entry)
        return {"prices": sizes, "priceSheets": sorted(
            ({"month": source.month, "collectedAt": source.collected_at.isoformat()} for source in prices.sources.values()),
            key=lambda sheet: (sheet["month"], sheet["collectedAt"]),
        )}

    def _metrics(self, plan_id: str, resources: list[dict], evidence: dict) -> None:
        needed = resources_needing_metrics(self._inputs(resources, evidence), *self._period(evidence))
        regions = {resource["id"]: resource["location"].replace(" ", "") for resource in resources}
        pools = {resource["id"] for resource in resources if resource["resourceType"] == POOL}
        groups: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
        for resource_id in needed:
            # A pool's usage includes scale sets it has since replaced.
            for target in evidence["resources"][resource_id]["scaleSets"] if resource_id in pools else [resource_id]:
                parts = target.split("/")
                groups.setdefault((parts[2], regions[resource_id], "/".join(parts[6:8])), []).append((resource_id, target))
        batches = [(group, targets[start:start + azure_monitor.MAX_BATCH]) for group, targets in sorted(groups.items())
                   for start in range(0, len(targets), azure_monitor.MAX_BATCH)]
        if not batches:
            return
        window, _ = self._period(evidence)
        token = lru_cache(maxsize=1)(lambda: identity.for_backend_operation().get_token(azure_monitor.SCOPE))
        issues: dict[str, str] = {}
        totals: dict[str, dict[date, list[float]]] = {}

        def report(done):
            self._store.update_status(plan_id, self._running(
                "metrics", f"Reading metrics: {done} of {len(batches)} requests", round(done / len(batches), 2),
            ))

        def read(batch):
            (subscription, region, namespace), targets = batch
            return azure_monitor.get_running_counts(
                token(), subscription, region, namespace, [target for _, target in targets], *window,
            )

        report(0)
        with ThreadPoolExecutor(max_workers=_METRIC_WORKERS) as executor:
            futures = {executor.submit(read, batch): batch for batch in batches}
            for done, future in enumerate(as_completed(futures), 1):
                targets = futures[future][1]
                try:
                    counts = future.result()
                except Exception as exc:  # noqa: BLE001 - billing ranges remain usable
                    denied = isinstance(exc, azure_monitor.MetricsError) and exc.status in (401, 403)
                    logging.warning("Metrics unavailable for %d planned resources: %s", len(targets), exc)
                    issues.update({resource_id: "accessDenied" if denied else "unavailable" for resource_id, _ in targets})
                    counts = {}
                for resource_id, target in targets:
                    for day, values in counts.get(target, {}).items():
                        total = totals.setdefault(resource_id, {})
                        total[day] = [a + b for a, b in zip(total[day], values)] if day in total else values
                report(done)
        for resource_id in needed:
            entry = evidence["resources"][resource_id]
            if resource_id in issues:
                entry["metricsIssue"] = issues[resource_id]
            elif resource_id in totals:
                entry["running"] = {day.isoformat(): [round(value, 2) for value in values]
                                    for day, values in totals[resource_id].items()}
            else:
                entry["metricsIssue"] = "noData"

    # ── Results ─────────────────────────────────────────────────────────────
    @staticmethod
    def _period(evidence: dict) -> tuple[tuple[date, date], list[date]]:
        window = evidence["window"]
        return ((date.fromisoformat(window["start"]), date.fromisoformat(window["end"])),
                [date.fromisoformat(day) for day in evidence["completeDates"]])

    @staticmethod
    def _inputs(resources: list[dict], evidence: dict) -> list[PlanResource]:
        result = []
        for resource in resources:
            entry = evidence["resources"][resource["id"]]
            running = entry.get("running")
            result.append(PlanResource(
                id=resource["id"], subscription_id=resource["subscriptionId"], location=resource["location"],
                size=resource["size"], is_vm=resource["resourceType"] == VM, zones=tuple(resource["zones"]),
                created=date.fromisoformat(resource["created"]) if resource["created"] else None,
                requirements={**resource["requirements"],
                              **({"billedHours": "Unknown"} if entry["hoursIncomplete"] else {})},
                instance_hours={date.fromisoformat(day): hours for day, hours in entry["hours"].items()},
                billed=[Billed(*item) for item in entry["billed"]],
                running={date.fromisoformat(day): counts for day, counts in running.items()} if running else None,
                metrics_issue=entry.get("metricsIssue"),
            ))
        return result

    @staticmethod
    def _price_book(evidence: dict) -> dict[tuple[str, str], SizePrices]:
        return {(entry["location"], entry["size"]): SizePrices(
            entry.get("reason"), frozenset(entry.get("offers", ())),
            {(source_id, currency): prices for source_id, currency, prices in entry.get("sources", ())},
        ) for entry in evidence["prices"]}

    def _answer(self, plan_id: str, owner: Owner, sharing: str, build: Callable) -> tuple[dict, dict, dict | None]:
        if sharing not in SHARING:
            raise PlanError("invalid_request", f"sharing must be one of: {', '.join(SHARING)}.", 400)
        request = self._request(plan_id, owner)
        status = self._store.read_status(plan_id) or {}
        evidence = self._store.read_evidence(plan_id) if status.get("status") == "ready" else None
        if evidence is None:
            raise PlanError("plan_not_ready", "The plan has not finished.", 409)
        if evidence.get("version") != _EVIDENCE_VERSION:
            raise PlanError("plan_not_found", "This plan was made by an earlier version of the app. Create it again.", 404)
        return request, evidence, build(evidence, self._inputs(request["resources"], evidence), *self._period(evidence))

    def shopping_list(self, plan_id: str, owner: Owner, sharing: str) -> dict:
        request, evidence, result = self._answer(
            plan_id, owner, sharing, lambda evidence, *args: build_shopping_list(*args, self._price_book(evidence), sharing=sharing),
        )
        if request["notFound"]:
            result["excluded"].append({"reason": "notFound", "resourceIds": request["notFound"]})
        return {
            "window": evidence["window"], "existingReservationsDeducted": False,
            **result, "zoneMappings": request["zoneMappings"], "priceSheets": evidence["priceSheets"],
        }

    def running_count(self, plan_id: str, owner: Owner, sharing: str, line_id: str) -> dict:
        _, _, result = self._answer(
            plan_id, owner, sharing, lambda _, *args: build_running_count(*args, line_id=line_id, sharing=sharing),
        )
        if result is None:
            raise PlanError("line_not_found", "This line does not exist for the chosen sharing option.", 404)
        return result


service = PlanService()
