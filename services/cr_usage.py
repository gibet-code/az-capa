"""Capacity-reservation daily usage pipeline: the CR-specific Cost Management
filter, wired to the generic :class:`~services.usage_refresh.RefreshPipeline` over
the capacity-reservation usage tables.

Shares scope resolution, planning, paging, and flush with :mod:`services.vm_usage`,
but opts into rolling refresh and reconciliation in :class:`RefreshPipeline`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from core import settings
from clients.cost_management import combine_filters, dimension_filter
from .usage_refresh import RefreshPipeline
from storage.usage_store import UsageStore

# Cost Management ``ResourceType`` dimension value for capacity reservation
# groups. Unused-reservation charges are attributed to the reservation group
# resource, so filtering on this type isolates them from ordinary VM meters.
# NOTE: verify against your billing data — adjust if CR usage surfaces under a
# different ResourceType/MeterCategory in your agreement.
CR_RESOURCE_TYPES = ["microsoft.compute/capacityreservationgroups"]


def build_cr_filter(resource_ids=None, subscription_ids=None) -> dict | None:
    """Build the Cost Management filter for capacity-reservation usage.

    Location is a read-time boundary (see ``docs/specs/app-scope.md`` > Location Scope
    Enforcement), not a collection-time gate: collection stores the location
    superset within the subscription/billing boundary, so no ``ResourceLocation``
    filter is sent here.
    """
    filters = [dimension_filter("ResourceType", CR_RESOURCE_TYPES)]
    if subscription_ids:
        filters.append(dimension_filter("SubscriptionId", list(subscription_ids)))
    if resource_ids:
        filters.append(dimension_filter("ResourceId", list(resource_ids)))
    return combine_filters(filters)


_store = UsageStore(
    settings.cr_usage_table_name,
    settings.cr_usage_checkpoint_table_name,
    settings.cr_usage_summary_table_name,
    projection_version=2,
    usage_dimension_keys=("pricingModel",),
)
_legacy_store = UsageStore(
    settings.cr_usage_table_name,
    settings.cr_usage_checkpoint_table_name,
    settings.cr_usage_summary_table_name,
)


class CrUsagePipeline(RefreshPipeline):
    """Keep the legacy read projection until the pricing-model backfill commits."""

    def resolve_plan(self, _request: dict) -> dict:
        plan = super().resolve_plan(_request)
        if plan["action"] != "load":
            return plan
        plan["projectionVersion"] = 2
        plan["newState"]["projectionVersion"] = 2
        units = plan["workUnits"]
        if units:
            # Only the common backfilled window is safe to clean across the scope.
            plan["newState"]["legacyCleanupStart"] = max(unit["start"] for unit in units)
            plan["newState"]["legacyCleanupEnd"] = min(unit["end"] for unit in units)
        return plan

    @staticmethod
    def _require_current_version(request: dict) -> None:
        if request.get("projectionVersion") != 2:
            raise ValueError("CR usage format changed. Start a new refresh; no flush is required.")

    def fetch_and_store_page(self, page_input: dict) -> dict:
        try:
            self._require_current_version(page_input)
            if page_input.get("grouping") != ["ResourceId", "PricingModel"]:
                raise ValueError("CR usage requires ResourceId and PricingModel grouping.")
        except ValueError as exc:
            logging.error("CR usage page refused: %s", exc)
            return {"status": "error", "error": str(exc)}
        return super().fetch_and_store_page(page_input)

    def reconcile_window(self, request: dict) -> dict:
        self._require_current_version(request)
        return super().reconcile_window(request)

    def write_state(self, new_state: dict) -> dict:
        self._require_current_version(new_state)
        run_id = new_state.get("collectionRunId")
        if not run_id:
            raise ValueError("CR usage publication requires a collection run ID.")
        previous = self._store.get_state()
        state = dict(new_state)
        if previous is None:
            state["legacyCleanupStart"] = None
            state["legacyCleanupEnd"] = None
            state["legacyCutoverRunId"] = None
        elif previous.get("projectionVersion") == 2:
            for key in ("legacyCleanupStart", "legacyCleanupEnd", "legacyCutoverRunId"):
                state[key] = previous.get(key)
        else:
            state["legacyCutoverRunId"] = run_id

        self._store.set_state(state)
        cleanup_start = state.get("legacyCleanupStart")
        cleanup_end = state.get("legacyCleanupEnd")
        if not cleanup_start or not cleanup_end or state.get("legacyCutoverRunId") == run_id:
            return {"ok": True}
        try:
            cleanup = _legacy_store.reconcile_window(
                cleanup_start, cleanup_end, "pricing-model-legacy-cleanup", state["subs"],
            )
            state.update(legacyCleanupStart=None, legacyCleanupEnd=None, legacyCutoverRunId=None)
            self._store.set_state(state)
        except Exception:  # noqa: BLE001 - publication succeeded; retain the persisted cleanup marker
            logging.exception("CR legacy usage cleanup failed; a later successful refresh will retry.")
            return {
                "ok": True,
                "warning": "CR usage is available, but legacy cleanup failed and will be retried.",
            }
        return {"ok": True, "legacyRowsDeleted": cleanup["deleted"]}

# The single object the durable triggers delegate to (resolve_plan, status,
# fetch_and_store_page, delete_subscriptions, write_state, flush_*).
pipeline = CrUsagePipeline(
    build_cr_filter,
    _store,
    refresh_window_days=settings.cr_usage_refresh_window_days,
    grouping_dimensions=("ResourceId", "PricingModel"),
)

USAGE_FIELDS = (
    "unusedHours",
    "unusedCost",
    "lastDayUnusedHours",
    "lastDayUnusedCost",
    "last7DaysUnusedHours",
    "last7DaysUnusedCost",
    "last30DaysUnusedHours",
    "last30DaysUnusedCost",
    "pricingModelUsage",
)


def _resource_identity(resource_id: str) -> dict | None:
    parts = resource_id.strip().lower().split("/")
    try:
        subscription_index = parts.index("subscriptions")
        resource_group_index = parts.index("resourcegroups")
        group_index = parts.index("capacityreservationgroups")
        reservation_index = parts.index("capacityreservations")
        subscription_id = parts[subscription_index + 1]
        resource_group = parts[resource_group_index + 1]
        group_name = parts[group_index + 1]
        reservation_name = parts[reservation_index + 1]
    except (ValueError, IndexError):
        return None
    return {
        "id": resource_id.strip().lower(),
        "resourceType": "microsoft.compute/capacityreservationgroups/capacityreservations",
        "name": reservation_name,
        "subscriptionId": subscription_id,
        "subscriptionName": None,
        "resourceGroup": resource_group,
        "location": None,
        "logicalZone": None,
        "physicalZone": None,
        "vmSize": None,
        "capacityReservationGroupId": "/".join(parts[:group_index + 2]),
        "capacityReservationGroupName": group_name,
    }


def _rolling_total(values: list[float | None], days: int) -> float | None:
    window = values[-days:]
    if len(window) < days or any(value is None for value in window):
        return None
    return sum(window)


def _sum_usage_series(values: list[float | None], addition: list[float | None]) -> list[float | None]:
    merged = list(values)
    for index, value in enumerate(addition):
        if value is None:
            continue
        merged[index] = (merged[index] or 0.0) + float(value)
    return merged


def _series_with_totals(hours: list[float | None], costs: list[float | None]) -> dict:
    return {
        "unusedHours": hours,
        "unusedCost": costs,
        "lastDayUnusedHours": _rolling_total(hours, 1),
        "lastDayUnusedCost": _rolling_total(costs, 1),
        "last7DaysUnusedHours": _rolling_total(hours, 7),
        "last7DaysUnusedCost": _rolling_total(costs, 7),
        "last30DaysUnusedHours": _rolling_total(hours, 30),
        "last30DaysUnusedCost": _rolling_total(costs, 30),
    }


def _pricing_model(value) -> str:
    text = str(value or "").strip()
    return text or "Unknown"


def usage_view(subscription_ids) -> tuple[dict, dict[str, dict]]:
    """Return response metadata and rolling usage rows keyed by resource ID."""
    state = _store.get_state()
    finalization_lag_days = settings.cost_finalization_lag_days()
    if state is None:
        return {
            "schemaVersion": 1,
            "usage": {
                "currency": None,
                "dates": [],
                "coverageStart": None,
                "coverageEnd": None,
                "finalizationLagDays": finalization_lag_days,
                "isAvailable": False,
                "pricingModelBreakdown": {"isAvailable": False, "values": []},
            },
        }, {}

    coverage_start = datetime.strptime(state["coverageStart"], "%Y-%m-%d").date()
    coverage_end = datetime.strptime(state["coverageEnd"], "%Y-%m-%d").date()
    dates = [coverage_end - timedelta(days=offset) for offset in range(29, -1, -1)]
    date_strings = [value.isoformat() for value in dates]
    projection_current = _store.projection_is_current(state)
    active_projection_version = state.get("projectionVersion")
    projection_available = active_projection_version in (1, 2)
    source_entities = (
        _store.query_usage_summaries(subscription_ids, projection_version=active_projection_version)
        if projection_available else []
    )
    if not projection_available:
        return {
            "schemaVersion": 1,
            "usage": {
                "currency": None,
                "dates": date_strings,
                "coverageStart": state["coverageStart"],
                "coverageEnd": state["coverageEnd"],
                "finalizationLagDays": finalization_lag_days,
                "isAvailable": False,
                "pricingModelBreakdown": {"isAvailable": False, "values": []},
            },
        }, {}
    summaries: dict[str, dict] = {}
    currencies = set()
    pricing_models = set()
    for entity in source_entities:
        identity = _resource_identity(str(entity.get("ResourceId") or ""))
        if identity is None:
            continue
        hours: list[float | None] = []
        costs: list[float | None] = []
        has_current_value = False
        for usage_date, date_text in zip(dates, date_strings):
            if usage_date < coverage_start:
                hours.append(None)
                costs.append(None)
                continue
            slot = usage_date.toordinal() % 30
            suffix = f"{slot:02d}"
            hours_match = entity.get(f"HoursDate{suffix}") == date_text
            cost_match = entity.get(f"CostDate{suffix}") == date_text
            hours.append(float(entity.get(f"Hours{suffix}") or 0.0) if hours_match else 0.0)
            costs.append(float(entity.get(f"Cost{suffix}") or 0.0) if cost_match else 0.0)
            has_current_value = has_current_value or hours_match or cost_match
        if not has_current_value:
            continue
        currency = str(entity.get("Currency") or "").strip()
        if currency:
            currencies.add(currency)
        pricing_model = _pricing_model(entity.get("PricingModel"))
        row = summaries.get(identity["id"])
        if row is None:
            row = {
                **identity,
                "unusedHours": [None if value is None else 0.0 for value in hours],
                "unusedCost": [None if value is None else 0.0 for value in costs],
                "pricingModelUsage": {},
            }
            summaries[identity["id"]] = row
        row["unusedHours"] = _sum_usage_series(row["unusedHours"], hours)
        row["unusedCost"] = _sum_usage_series(row["unusedCost"], costs)
        row["pricingModelUsage"][pricing_model] = _series_with_totals(hours, costs)
        pricing_models.add(pricing_model)
    for row in summaries.values():
        row.update(_series_with_totals(row["unusedHours"], row["unusedCost"]))
    if len(currencies) > 1:
        raise ValueError(f"CR usage contains multiple currencies: {sorted(currencies)}")
    pricing_model_breakdown_available = active_projection_version >= 2 and projection_current
    return {
        "schemaVersion": 1,
        "usage": {
            "currency": next(iter(currencies), None),
            "dates": date_strings,
            "coverageStart": state["coverageStart"],
            "coverageEnd": state["coverageEnd"],
            "finalizationLagDays": finalization_lag_days,
            "isAvailable": True,
            "pricingModelBreakdown": {
                "isAvailable": pricing_model_breakdown_available,
                "values": sorted(pricing_models),
            },
        },
    }, summaries


def empty_usage(metadata: dict) -> dict:
    """Return a zero/null usage payload aligned to the shared response dates."""
    usage = metadata["usage"]
    coverage_start = usage.get("coverageStart")
    values = [
        None if not usage.get("isAvailable") or (coverage_start and date_text < coverage_start) else 0.0
        for date_text in usage.get("dates") or []
    ]
    return {
        "unusedHours": list(values),
        "unusedCost": list(values),
        "lastDayUnusedHours": _rolling_total(values, 1),
        "lastDayUnusedCost": _rolling_total(values, 1),
        "last7DaysUnusedHours": _rolling_total(values, 7),
        "last7DaysUnusedCost": _rolling_total(values, 7),
        "last30DaysUnusedHours": _rolling_total(values, 30),
        "last30DaysUnusedCost": _rolling_total(values, 30),
        "pricingModelUsage": {},
    }


def usage_metrics(summary: dict) -> dict:
    """Project only usage fields when enriching a live Resource Graph row."""
    return {field: summary.get(field) for field in USAGE_FIELDS}
