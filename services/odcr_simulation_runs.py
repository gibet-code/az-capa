"""Lifecycle of ODCR simulations: start, collect once, then answer from evidence."""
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
from services.odcr_coverage_decisions import MAX_RESOURCE_IDS, normalize_vm_resource_id, subscription_id_from_resource_id
from services.odcr_history import MATCH_COLUMNS, HistoryMatcher, compute_hours, open_window, pricing_bucket
from services.odcr_resource_inventory import VM, POOL
from services.odcr_simulation import (
    MIN_OBSERVED_DAYS, SHARING, SimulationResource, build_running_count, build_shopping_list,
    resources_needing_metrics,
)
from services.odcr_simulation_inventory import load_selection
from storage.odcr_simulation_store import OdcrSimulationStore, SimulationDeletedError

LIFETIME = timedelta(hours=24)
_METRIC_WORKERS = 32
_COLUMNS = [
    "Date", "Quantity", "UnitOfMeasure", "CostInBillingCurrency", "BillingCurrency", "PricingModel", "Term",
    "VmSize", *MATCH_COLUMNS,
]


class SimulationError(Exception):
    def __init__(self, code: str, message: str, status: int, **details) -> None:
        self.code, self.message, self.status, self.details = code, message, status, details
        super().__init__(message)


@dataclass(frozen=True)
class Owner:
    tenant_id: str
    object_id: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_resource_ids(payload: object) -> tuple[str, ...]:
    if not isinstance(payload, dict) or set(payload) != {"resourceIds"} or not isinstance(payload["resourceIds"], list):
        raise SimulationError("invalid_request", "resourceIds is required.", 400)
    try:
        values = tuple(dict.fromkeys(normalize_vm_resource_id(value) for value in payload["resourceIds"]))
    except ValueError as exc:
        raise SimulationError("invalid_request", str(exc), 400) from exc
    if not 1 <= len(values) <= MAX_RESOURCE_IDS:
        raise SimulationError("invalid_request", f"Select 1 to {MAX_RESOURCE_IDS} resources.", 400)
    return values


class SimulationService:
    def __init__(self, store: OdcrSimulationStore | None = None, loader_factory=CostDetailsProjectionLoader) -> None:
        self._store = store or OdcrSimulationStore()
        self._loader_factory = loader_factory

    def create(self, token: str, owner: Owner, resource_ids: tuple[str, ...], scope: ResolvedAppScope) -> str:
        """Check access with the caller's token and save the selection. Nothing runs yet."""
        subscriptions = {subscription_id_from_resource_id(value) for value in resource_ids}
        denied = "Every resource must be within application scope and visible to the signed-in user."
        if not subscriptions.issubset({value.lower() for value in scope.subscription_ids}):
            raise SimulationError("resource_not_accessible", denied, 403)
        resources, mappings = load_selection(token, resource_ids, scope.configured.locations)
        missing = sorted(set(resource_ids).difference(resource["id"] for resource in resources))
        if missing:
            raise SimulationError("resource_not_accessible", denied, 403, resourceIds=missing)
        simulation_id, now = uuid.uuid4().hex, _now()
        self._store.create(simulation_id, {
            "owner": {"tenantId": owner.tenant_id, "objectId": owner.object_id},
            "createdAt": now.isoformat(), "expiresAt": (now + LIFETIME).isoformat(),
            "resources": resources, "zoneMappings": mappings,
        }, self._running("queued", "Starting"))
        return simulation_id

    @staticmethod
    def _running(phase: str, label: str, complete: float | None = None) -> dict:
        """``complete`` is None while the phase can't be measured."""
        return {"status": "running", "progress": {"phase": phase, "complete": complete, "label": label}}

    def _request(self, simulation_id: str, owner: Owner) -> dict:
        request = self._store.read_request(simulation_id)
        if (request is None or request["owner"] != {"tenantId": owner.tenant_id, "objectId": owner.object_id}
                or datetime.fromisoformat(request["expiresAt"]) <= _now()):
            raise SimulationError("simulation_not_found", "This simulation does not exist or has expired.", 404)
        return request

    def status(self, simulation_id: str, owner: Owner) -> dict:
        request = self._request(simulation_id, owner)
        status = self._store.read_status(simulation_id)
        if status is None:
            raise SimulationError("simulation_not_found", "This simulation does not exist or has expired.", 404)
        return {"simulationId": simulation_id, **status, "expiresAt": request["expiresAt"]}

    def mark_stopped(self, simulation_id: str) -> None:
        """The background job ended without reporting a result."""
        status = self._store.read_status(simulation_id)
        if status and status["status"] == "running":
            self._fail(simulation_id, "collection_failed", "The simulation stopped unexpectedly. Try again.")

    def discard(self, simulation_id: str, owner: Owner | None = None) -> None:
        if owner is not None:
            self._request(simulation_id, owner)
        self._store.delete(simulation_id)

    def _fail(self, simulation_id: str, code: str, message: str) -> None:
        self._store.update_status(simulation_id, {"status": "failed", "error": {"code": code, "message": message}})

    # ── Collection ──────────────────────────────────────────────────────────
    def collect(self, simulation_id: str, *, today: date | None = None) -> str:
        """Gather billing and metric evidence once. Failures become a readable status."""
        request = self._store.read_request(simulation_id)
        if request is None:
            return "discarded"
        try:
            self._store.update_status(simulation_id, self._running("billing", "Reading billing data"))
            evidence = self._billing(request["resources"], today or _now().date())
            self._metrics(simulation_id, request["resources"], evidence)
            self._store.complete(simulation_id, evidence, {"status": "ready"})
            return "ready"
        except SimulationDeletedError:
            return "discarded"
        except SimulationError as exc:
            self._fail(simulation_id, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - reported through the status route
            logging.exception("ODCR simulation collection failed")
            self._fail(simulation_id, "collection_failed", str(exc))
        return "failed"

    def _billing(self, resources: list[dict], today: date) -> dict:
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
            resource_id: {"priced": {}, "mix": {}, "scaleSets": set(), "hoursIncomplete": False} for resource_id in by_id
        }
        with open_window(self._loader_factory(), today, _COLUMNS) as (metadata, window, complete, read):
            if read is None:
                raise SimulationError("no_billing_data", "No billing data is available yet.", 409)
            if len(complete) < MIN_OBSERVED_DAYS:
                raise SimulationError(
                    "incomplete_billing_data",
                    f"Only {len(complete)} of the last {window['days']} days have complete billing data from every "
                    f"billing source; {MIN_OBSERVED_DAYS} are required.", 409,
                )
            for batch in read.batches():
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
                    if bucket != "Spot" and size and size == (resource["size"] or "").lower():
                        price = entry["priced"].setdefault(currency, [0.0, 0.0])
                        price[0] += cost
                        price[1] += hours
                        entry["mix"][bucket] = entry["mix"].get(bucket, 0.0) + hours
            for resource_id, entry in found.items():
                per_day = {day: list(values.values()) for day, values in instances.get(resource_id, {}).items()}
                for day, hours in loose.get(resource_id, {}).items():
                    # Without instance names, assume as few instances as the hours allow.
                    if hours > 0:
                        per_day.setdefault(day, []).extend([24.0] * int(hours // 24) + [hours % 24])
                entry["hours"] = per_day
                entry["scaleSets"] = sorted(entry["scaleSets"])
            return {"window": window, "completeDates": complete, "publishedAt": metadata.published_at.isoformat(),
                    "resources": found}

    def _metrics(self, simulation_id: str, resources: list[dict], evidence: dict) -> None:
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
            self._store.update_status(simulation_id, self._running(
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
                    logging.warning("Metrics unavailable for %d simulated resources: %s", len(targets), exc)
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
    def _inputs(resources: list[dict], evidence: dict) -> list[SimulationResource]:
        result = []
        for resource in resources:
            entry = evidence["resources"][resource["id"]]
            running = entry.get("running")
            result.append(SimulationResource(
                id=resource["id"], subscription_id=resource["subscriptionId"], location=resource["location"],
                size=resource["size"], is_vm=resource["resourceType"] == VM, zones=tuple(resource["zones"]),
                created=date.fromisoformat(resource["created"]) if resource["created"] else None,
                requirements={**resource["requirements"],
                              **({"billedHours": "Unknown"} if entry["hoursIncomplete"] else {})},
                instance_hours={date.fromisoformat(day): hours for day, hours in entry["hours"].items()},
                priced={currency: tuple(value) for currency, value in entry["priced"].items()},
                pricing_mix=entry["mix"],
                running={date.fromisoformat(day): counts for day, counts in running.items()} if running else None,
                metrics_issue=entry.get("metricsIssue"),
            ))
        return result

    def _answer(self, simulation_id: str, owner: Owner, sharing: str, build: Callable) -> tuple[dict, dict, dict | None]:
        if sharing not in SHARING:
            raise SimulationError("invalid_request", f"sharing must be one of: {', '.join(SHARING)}.", 400)
        request = self._request(simulation_id, owner)
        status = self._store.read_status(simulation_id) or {}
        evidence = self._store.read_evidence(simulation_id) if status.get("status") == "ready" else None
        if evidence is None:
            raise SimulationError("simulation_not_ready", "The simulation has not finished.", 409)
        return request, evidence, build(self._inputs(request["resources"], evidence), *self._period(evidence))

    def shopping_list(self, simulation_id: str, owner: Owner, sharing: str) -> dict:
        request, evidence, result = self._answer(
            simulation_id, owner, sharing, lambda *args: build_shopping_list(*args, sharing=sharing),
        )
        return {
            "window": evidence["window"], "completeDays": len(evidence["completeDates"]),
            "publishedAt": evidence["publishedAt"], "existingReservationsDeducted": False,
            **result, "zoneMappings": request["zoneMappings"],
        }

    def running_count(self, simulation_id: str, owner: Owner, sharing: str, line_id: str) -> dict:
        _, _, result = self._answer(
            simulation_id, owner, sharing, lambda *args: build_running_count(*args, line_id=line_id, sharing=sharing),
        )
        if result is None:
            raise SimulationError("line_not_found", "This line does not exist for the chosen sharing option.", 404)
        return result


service = SimulationService()
