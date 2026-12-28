from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from azure.data.tables import UpdateMode

from core import settings
from functions._durable import run_refresh
from services import cr_usage
from storage.usage_store import UsageStore, resource_partition_key
from tests.storage.test_usage_reconciliation import _Table


RESOURCE_ID = (
    "/subscriptions/sub-a/resourceGroups/rg-a/providers/Microsoft.Compute/"
    "capacityReservationGroups/group-a/capacityReservations/reservation-a"
)


class UsageSummaryProjectionTests(unittest.TestCase):
    def test_existing_checkpoint_requires_one_projection_rebuild(self):
        store = UsageStore(lambda: "daily", lambda: "state", lambda: "summary")

        self.assertFalse(store.projection_is_current({}))
        self.assertTrue(store.projection_is_current({"projectionVersion": 1}))

    @patch.object(settings, "cost_finalization_lag_days", return_value=2)
    def test_upsert_projects_split_metrics_into_the_same_daily_slot(self, _lag):
        store = UsageStore(lambda: "daily", lambda: "state", lambda: "summary")
        daily_table = MagicMock()
        summary_table = MagicMock()
        store._data_table = MagicMock(return_value=daily_table)
        store._summary_table = MagicMock(return_value=summary_table)
        usage_date = (datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat()

        store.upsert_daily_records([{
            "resourceId": RESOURCE_ID,
            "subscriptionId": "SUB-A",
            "date": usage_date,
            "currency": "EUR",
            "uptimeHours": 3.5,
        }], merge=True)
        store.upsert_daily_records([{
            "resourceId": RESOURCE_ID,
            "subscriptionId": "SUB-A",
            "date": usage_date,
            "currency": "EUR",
            "cost": 9.25,
        }], merge=True)

        first_summary = summary_table.submit_transaction.call_args_list[0].args[0][0]
        second_summary = summary_table.submit_transaction.call_args_list[1].args[0][0]
        slot = datetime.strptime(usage_date, "%Y-%m-%d").date().toordinal() % 30
        suffix = f"{slot:02d}"
        self.assertEqual("sub-a", first_summary[1]["PartitionKey"])
        self.assertEqual(3.5, first_summary[1][f"Hours{suffix}"])
        self.assertNotIn(f"Cost{suffix}", first_summary[1])
        self.assertEqual(9.25, second_summary[1][f"Cost{suffix}"])
        self.assertNotIn(f"Hours{suffix}", second_summary[1])
        self.assertEqual(UpdateMode.MERGE, first_summary[2]["mode"])


class UsageViewTests(unittest.TestCase):
    def _entity(self, coverage_end: str, pricing_model: str, hours: float, cost: float) -> dict:
        usage_date = datetime.strptime(coverage_end, "%Y-%m-%d").date()
        suffix = f"{usage_date.toordinal() % 30:02d}"
        return {
            "ResourceId": RESOURCE_ID,
            "Currency": "EUR",
            "PricingModel": pricing_model,
            f"HoursDate{suffix}": coverage_end,
            f"Hours{suffix}": hours,
            f"CostDate{suffix}": coverage_end,
            f"Cost{suffix}": cost,
        }

    @patch.object(settings, "cost_finalization_lag_days", return_value=2)
    def test_usage_view_returns_shared_currency_dates_and_zero_filled_series(self, _lag):
        state = {"coverageStart": "2026-07-22", "coverageEnd": "2026-08-20", "projectionVersion": 2}
        with patch.object(cr_usage._store, "get_state", return_value=state), patch.object(
            cr_usage._store,
            "query_usage_summaries",
            return_value=[
                self._entity("2026-08-20", "OnDemand", 3.5, 9.25),
                self._entity("2026-08-20", "SavingsPlan", 2.0, 4.0),
            ],
        ):
            metadata, rows = cr_usage.usage_view(["sub-a"])

        row = rows[RESOURCE_ID.lower()]
        self.assertEqual("EUR", metadata["usage"]["currency"])
        self.assertEqual(2, metadata["usage"]["finalizationLagDays"])
        self.assertEqual(30, len(metadata["usage"]["dates"]))
        self.assertEqual(30, len(row["unusedHours"]))
        self.assertEqual(5.5, row["lastDayUnusedHours"])
        self.assertEqual(5.5, row["last7DaysUnusedHours"])
        self.assertEqual(5.5, row["last30DaysUnusedHours"])
        self.assertEqual({"OnDemand", "SavingsPlan"}, set(row["pricingModelUsage"]))
        self.assertTrue(metadata["usage"]["pricingModelBreakdown"]["isAvailable"])
        self.assertEqual(["OnDemand", "SavingsPlan"], metadata["usage"]["pricingModelBreakdown"]["values"])
        self.assertEqual("reservation-a", row["name"])
        self.assertEqual("group-a", row["capacityReservationGroupName"])

    def test_usage_view_marks_incomplete_windows_unknown(self):
        state = {"coverageStart": "2026-08-15", "coverageEnd": "2026-08-20", "projectionVersion": 2}
        with patch.object(cr_usage._store, "get_state", return_value=state), patch.object(
            cr_usage._store, "query_usage_summaries", return_value=[self._entity("2026-08-20", "OnDemand", 3.5, 9.25)]
        ):
            _, rows = cr_usage.usage_view(["sub-a"])

        row = rows[RESOURCE_ID.lower()]
        self.assertEqual(3.5, row["lastDayUnusedHours"])
        self.assertIsNone(row["last7DaysUnusedHours"])
        self.assertIsNone(row["last30DaysUnusedCost"])

    def test_incomplete_projection_is_not_visible(self):
        state = {"coverageStart": "2026-07-22", "coverageEnd": "2026-08-20"}
        with patch.object(cr_usage._store, "get_state", return_value=state), patch.object(
            cr_usage._store, "query_usage_summaries", return_value=[]
        ) as query_summaries:
            metadata, rows = cr_usage.usage_view(["sub-a"])

        self.assertFalse(metadata["usage"]["isAvailable"])
        self.assertEqual({}, rows)
        self.assertTrue(all(value is None for value in cr_usage.empty_usage(metadata)["unusedHours"]))
        query_summaries.assert_not_called()

    def test_empty_legacy_projection_remains_available_during_migration(self):
        state = {"coverageStart": "2026-07-22", "coverageEnd": "2026-08-20", "projectionVersion": 1}
        with patch.object(cr_usage._store, "get_state", return_value=state), patch.object(
            cr_usage._store, "query_usage_summaries", return_value=[],
        ):
            metadata, rows = cr_usage.usage_view(["sub-a"])
        self.assertTrue(metadata["usage"]["isAvailable"])
        self.assertFalse(metadata["usage"]["pricingModelBreakdown"]["isAvailable"])
        self.assertEqual({}, rows)


@pytest.fixture
def migration(monkeypatch):
    day = datetime.now(timezone.utc).date() - timedelta(days=2)
    scope = {
        "method": settings.METHOD_PER_BILLING, "billingAccount": "account", "billingProfile": "profile",
        "subs": ["sub-a"], "configSelectors": {},
    }
    daily, summary, checkpoint = _Table(), _Table(), _Table()
    legacy = UsageStore(lambda: "daily", lambda: "state", lambda: "summary")
    current = UsageStore(
        lambda: "daily", lambda: "state", lambda: "summary",
        projection_version=2, usage_dimension_keys=("pricingModel",),
    )
    for store in (legacy, current):
        monkeypatch.setattr(store, "_data_table", lambda: daily)
        monkeypatch.setattr(store, "_summary_table", lambda: summary)
        monkeypatch.setattr(store, "_checkpoint_table", lambda: checkpoint)
    legacy.set_state({
        **scope, "coverageStart": (day - timedelta(days=89)).isoformat(), "coverageEnd": day.isoformat(),
    })
    base = {
        "resourceId": RESOURCE_ID, "subscriptionId": "sub-a", "date": day.isoformat(),
        "currency": "EUR", "uptimeHours": 10.0, "cost": 28.0,
    }
    older = {**base, "date": (day - timedelta(days=60)).isoformat()}
    outside_scope = {**base, "resourceId": RESOURCE_ID.replace("sub-a", "sub-b"), "subscriptionId": "sub-b"}
    legacy.upsert_daily_records([base, older, outside_scope])
    monkeypatch.setattr(cr_usage, "_store", current)
    monkeypatch.setattr(cr_usage, "_legacy_store", legacy)
    monkeypatch.setattr(settings, "cost_finalization_lag_days", lambda: 2)
    monkeypatch.setattr("services.usage_refresh._resolve_scope", lambda _: scope)
    pipeline = cr_usage.CrUsagePipeline(
        cr_usage.build_cr_filter, current, refresh_window_days=lambda: 40,
        grouping_dimensions=("ResourceId", "PricingModel"),
    )

    def page(model="OnDemand", hours=2, cost=4, next_link=None):
        return {"status": "ok", "payload": {"properties": {
            "columns": [{"name": name} for name in
                        ("ResourceId", "UsageDate", "PricingModel", "UsageQuantity", "Cost", "Currency")],
            "rows": [] if model is None else [
                [RESOURCE_ID, int(day.strftime("%Y%m%d")), model, hours, cost, "EUR"],
            ],
            "nextLink": next_link,
        }}}

    def run(run_id, responses):
        context = MagicMock(instance_id=run_id)
        context.call_activity.side_effect = lambda name, payload: (name, payload)
        names = {name: name for name in (
            "resolve", "fetch_page", "reconcile", "write_state", "delete_subscriptions",
        )}
        generator = run_refresh(context, names)
        response = None
        with patch("services.usage_refresh.for_backend_operation"), patch(
            "services.usage_refresh.post_query_once", side_effect=responses,
        ):
            while True:
                try:
                    name, payload = next(generator) if response is None else generator.send(response)
                except StopIteration as finished:
                    return finished.value
                if name == "resolve":
                    response = pipeline.resolve_plan(payload)
                else:
                    method = {
                        "fetch_page": pipeline.fetch_and_store_page,
                        "reconcile": pipeline.reconcile_window,
                        "write_state": pipeline.write_state,
                        "delete_subscriptions": pipeline.delete_subscriptions,
                    }[name]
                    response = method(payload)

    return current, legacy, daily, summary, page, run, base, older, outside_scope


@pytest.mark.parametrize("agreement", [settings.AGREEMENT_MCA, settings.AGREEMENT_EA])
def test_pricing_migration_failure_cutover_and_delayed_scoped_cleanup(migration, monkeypatch, agreement):
    current, _legacy, daily, summary, page, run, base, older, outside_scope = migration
    monkeypatch.setattr(settings, "cost_management_agreement_type", lambda: agreement)
    failure = {"status": "error", "error": "failed second page"}
    assert run("failed", [page(next_link="next"), failure])["stateWritten"] is False
    metadata, rows = cr_usage.usage_view(["sub-a"])
    assert metadata["usage"]["isAvailable"] is True
    assert metadata["usage"]["pricingModelBreakdown"]["isAvailable"] is False
    assert rows[RESOURCE_ID.lower()]["lastDayUnusedHours"] == 10.0
    responses = [page(next_link="next"), page("SavingsPlan", 8, 24)]
    if agreement == settings.AGREEMENT_EA:
        responses += [page(next_link="next"), page("SavingsPlan", 8, 24)]
    assert run("cutover", responses)["status"] == "completed"
    assert current.get_state()["legacyCleanupStart"] is not None
    metadata, rows = cr_usage.usage_view(["sub-a"])
    assert metadata["usage"]["pricingModelBreakdown"]["isAvailable"] is True
    assert rows[RESOURCE_ID.lower()]["lastDayUnusedHours"] == 10.0
    assert rows[RESOURCE_ID.lower()]["lastDayUnusedCost"] == 28.0
    legacy_key = (resource_partition_key(RESOURCE_ID), base["date"].replace("-", ""))
    assert legacy_key in daily.rows
    assert run("cutover", responses)["status"] == "completed", "Publication retries must not shorten rollback"
    assert legacy_key in daily.rows
    assert run("failed-after-cutover", [failure])["stateWritten"] is False
    assert legacy_key in daily.rows
    result = run("next-success", responses)
    assert result["legacyRowsDeleted"] == 1
    assert legacy_key not in daily.rows
    assert any(entity["UsageDate"] == older["date"] for entity in daily.rows.values())
    assert any(entity["SubscriptionId"] == outside_scope["subscriptionId"] for entity in daily.rows.values())
    assert any(entity.get("FormatVersion") == 2 for entity in daily.rows.values())
    assert not any(
        entity.get("FormatVersion", 1) == 1 and entity["PartitionKey"] == "sub-a"
        for entity in summary.rows.values()
    )
    assert current.get_state()["legacyCleanupStart"] is None


def test_legacy_cleanup_failure_is_reported_and_retried_without_disabling_usage(migration, monkeypatch, caplog):
    current, legacy, _daily, _summary, page, run, *_ = migration
    monkeypatch.setattr(settings, "cost_management_agreement_type", lambda: settings.AGREEMENT_MCA)
    run("cutover", [page()])
    with patch.object(legacy, "reconcile_window", side_effect=RuntimeError("storage unavailable")):
        result = run("cleanup-fails", [page()])
    assert result["status"] == "completed"
    assert "warning" in result
    assert "storage unavailable" in caplog.text
    assert current.get_state()["legacyCleanupStart"] is not None
    assert cr_usage.usage_view(["sub-a"])[0]["usage"]["pricingModelBreakdown"]["isAvailable"] is True
    assert run("cleanup-retry", [page()])["legacyRowsDeleted"] == 1
    assert current.get_state()["legacyCleanupStart"] is None


def test_successful_empty_pricing_backfill_is_ready_and_cleans_legacy_on_later_success(migration, monkeypatch):
    _current, _legacy, _daily, _summary, page, run, *_ = migration
    monkeypatch.setattr(settings, "cost_management_agreement_type", lambda: settings.AGREEMENT_MCA)
    assert run("cutover", [page(model=None)])["status"] == "completed"
    metadata, rows = cr_usage.usage_view(["sub-a"])
    assert metadata["usage"]["pricingModelBreakdown"] == {"isAvailable": True, "values": []}
    assert rows == {}
    assert run("next-success", [page(model=None)])["legacyRowsDeleted"] == 1


def test_inflight_legacy_cr_activity_cannot_write_or_publish_the_new_format(migration):
    current, *_ = migration
    pipeline = cr_usage.CrUsagePipeline(cr_usage.build_cr_filter, current, refresh_window_days=lambda: 40)
    result = pipeline.fetch_and_store_page({})
    assert result["status"] == "error"
    assert "no flush" in result["error"]
    assert pipeline.fetch_and_store_page({"projectionVersion": 2})["status"] == "error"
    with pytest.raises(ValueError, match="format changed"):
        pipeline.reconcile_window({})
    with pytest.raises(ValueError, match="format changed"):
        pipeline.write_state({})
    assert current.get_state()["projectionVersion"] == 1


if __name__ == "__main__":
    unittest.main()