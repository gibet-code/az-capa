from __future__ import annotations

import copy
import csv
import io
from datetime import date
from unittest.mock import patch

import pyarrow.parquet as pq
import pytest

from core import settings
from services.cost_details import CostDetailsPipeline, convert_batch, monthly_windows
from storage.cost_details_store import CURRENT, PREFIX


class Store:
    def __init__(self):
        self.documents = {}
        self.parquet = {}
        self.sources = {}

    def get_json(self, name):
        return copy.deepcopy(self.documents.get(name))

    def put_json(self, name, value):
        self.documents[name] = copy.deepcopy(value)

    def put_parquet(self, name, value):
        self.parquet[name] = value

    def physical_lines(self, name, offset, total):
        stream = io.BytesIO(self.sources[name][offset:total])
        position = offset
        for line in stream:
            position += len(line)
            yield position, line

    def json_records(self, prefix):
        return (copy.deepcopy(value) for key, value in self.documents.items() if key.startswith(prefix))


def test_previous_month_requires_successful_final_refresh_then_freezes():
    snapshots = {"2026-11": {"end": "2026-11-30", "finalizedAt": None}}
    before = monthly_windows(date(2026, 12, 4), date(2026, 12, 2), 5, snapshots)
    assert [item["month"] for item in before] == ["2026-11", "2026-12"]
    assert before[0]["finalizedAt"] is None
    after = monthly_windows(date(2026, 12, 20), date(2026, 12, 18), 5, snapshots)
    assert after[0]["start"] == "2026-11-01"
    assert after[0]["finalizedAt"] == "2026-12-20"
    snapshots["2026-11"] = after[0]
    assert [item["month"] for item in monthly_windows(
        date(2026, 12, 21), date(2026, 12, 19), 5, snapshots,
    )] == ["2026-12"]


def test_month_rollover_lag_leap_year_and_missed_finalization():
    first = monthly_windows(date(2028, 3, 1), date(2028, 2, 28), 1, {})
    assert first == [{"month": "2028-02", "start": "2028-02-01", "end": "2028-02-28", "finalizedAt": None}]
    pending = {"2027-12": {"end": "2027-12-30", "finalizedAt": None}}
    repaired = monthly_windows(date(2028, 3, 6), date(2028, 3, 4), 5, pending)
    assert [item["month"] for item in repaired] == ["2027-12", "2028-02", "2028-03"]
    assert repaired[0]["end"] == "2027-12-31"
    assert repaired[1]["end"] == "2028-02-29"
    assert repaired[1]["finalizedAt"] == "2028-03-06"


def _csv(rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["Date", "SubscriptionId", "Quantity", "CostInBillingCurrency", "AdditionalInfo", "Tags", "FutureField"])
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + buffer.getvalue().encode()


def test_conversion_resumes_after_complete_multiline_utf8_record_and_partitions_dates():
    store = Store()
    store.sources["raw"] = _csv([
        ["11/01/2026", "SUB-A", "48", "2.5", '{"owner":"pool"}\nnext line', '{"name":"caf\u00e9"}', "one"],
        ["2026-11-02", "sub-a", "24", "1.25", "second", "", "two"],
        ["2026-11-02", "sub-b", "24", "99", "outside scope", "", "three"],
    ])
    raw = store.sources["raw"]
    position = {"offset": 0, "columns": None}
    total_source_rows = 0
    with patch("services.cost_details._BATCH_BYTES", 1):
        # A tiny batch may contain only the header; the checkpoint must still advance.
        while not position.get("done"):
            batch = convert_batch(store, "raw", len(raw), position["offset"], position["columns"], "out", ["sub-a"])
            total_source_rows += batch["sourceRows"]
            position = batch
    records = [row for data in store.parquet.values() for row in pq.ParquetFile(io.BytesIO(data)).read().to_pylist()]
    assert total_source_rows == 3
    assert len(records) == 2
    assert records[0]["Date"] == date(2026, 11, 1)
    assert records[0]["Quantity"] == 48.0  # Aggregate hours must not be clamped to 24.
    assert records[0]["AdditionalInfo"] == '{"owner":"pool"}\nnext line'
    assert records[0]["Tags"] == '{"name":"caf\u00e9"}'
    assert records[1]["FutureField"] == "two"
    assert {name.split("/")[1] for name in store.parquet} == {"billing_date=2026-11-01", "billing_date=2026-11-02"}


def test_conversion_bounds_row_counts_and_rejects_bad_records():
    store = Store()
    store.sources["raw"] = _csv([["2026-11-01", "s", 1, 2, "", "", ""]] * 9)
    with patch("services.cost_details._MAX_ROWS", 2):
        result = convert_batch(store, "raw", len(store.sources["raw"]), 0, None, "out")
    assert result["sourceRows"] == 2
    assert result["offset"] < len(store.sources["raw"])
    assert result["shards"][0]["rows"] == 2
    store.sources["bad"] = b"Date,Quantity\n2026-11-01,1,extra\n"
    with pytest.raises(ValueError, match="header"):
        convert_batch(store, "bad", len(store.sources["bad"]), 0, None, "out")


def test_report_receipts_keep_signed_urls_out_of_activity_results():
    store = Store()
    pipeline = CostDetailsPipeline(store)
    unit = {"prefix": PREFIX + "runs/new/s/2026-11/", "scope": "/subscriptions/s",
            "start": "2026-11-01", "end": "2026-11-30", "metric": "AmortizedCost"}
    private = {"status": "ok", "parts": [{"url": "https://report.blob.core.windows.net/data?sig=secret", "bytes": 3}]}
    with patch("services.cost_details.for_backend_operation"), patch(
        "services.cost_details.client.request_report", return_value=private,
    ) as send:
        assert pipeline.report({"unit": unit}) == {"status": "ok", "partCount": 1}
        assert pipeline.report({"unit": unit}) == {"status": "ok", "partCount": 1}
    assert send.call_count == 1
    assert store.documents[unit["prefix"] + "private/report.json"] == private


def test_month_replacement_is_atomic_and_removes_absent_old_shards():
    store = Store()
    old = {"key": "s/2026-11", "prefix": PREFIX + "runs/old/s/2026-11/", "month": "2026-11",
           "scope": "/subscriptions/s", "end": "2026-11-30", "rows": 100, "shardCount": 3}
    retained = {**old, "key": "s/2026-10", "month": "2026-10", "prefix": PREFIX + "runs/retained/s/2026-10/"}
    store.documents[CURRENT] = {"generation": "old", "snapshots": {old["key"]: old, retained["key"]: retained}}
    pipeline = CostDetailsPipeline(store)
    assert store.get_json(CURRENT)["snapshots"][old["key"]]["rows"] == 100
    new = {**old, "prefix": PREFIX + "runs/new/s/2026-11/", "rows": 0, "shardCount": 0}
    request = {"plan": {"generation": "new", "fingerprint": "fp", "metric": "AmortizedCost"}, "summaries": [new]}
    result = pipeline.publish(request)
    active = store.get_json(CURRENT)["snapshots"]
    assert active[old["key"]]["rows"] == 0
    assert active[retained["key"]] == retained
    assert old["prefix"] in result["cleanup"]
    assert pipeline.publish(request) == result


def test_conversion_activity_is_idempotent_after_checkpoint():
    store = Store()
    pipeline = CostDetailsPipeline(store)
    unit = {"prefix": PREFIX + "runs/new/s/2026-11/", "subscriptions": None}
    raw_name = unit["prefix"] + "raw/0.csv"
    store.sources[raw_name] = _csv([["2026-11-01", "s", "1", "2", "", "", ""]])
    request = {"unit": unit, "part": 0, "offset": 0, "total": len(store.sources[raw_name])}
    first = pipeline.convert(request)
    store.sources.clear()
    assert pipeline.convert(request) == first


@pytest.mark.parametrize("value", ["0", "29", "invalid"])
def test_invalid_finalization_day_is_not_silently_defaulted(monkeypatch, value):
    monkeypatch.setenv("COST_DETAILS_FINALIZATION_DAY", value)
    with pytest.raises(ValueError, match="between 1 and 28"):
        settings.cost_details_finalization_day()


def test_plan_generates_monthly_requests_and_rejects_configuration_drift(monkeypatch):
    monkeypatch.setenv("COST_DETAILS_METRIC", "AmortizedCost")
    monkeypatch.setenv("COST_DETAILS_FINALIZATION_DAY", "5")
    monkeypatch.setenv("COST_FINALIZATION_LAG_DAYS", "2")
    store = Store()
    scope = {
        "method": "per-billing", "billingAccount": "account", "billingProfile": "profile",
        "subs": None, "configSelectors": {"subscriptions": [], "managementGroups": []},
    }
    with patch("services.cost_details._resolve_scope", return_value=scope), patch(
        "services.cost_details.for_backend_operation",
    ):
        plan = CostDetailsPipeline(store).resolve_plan({})
        assert 1 <= len(plan["workUnits"]) <= 2
        assert all(unit["start"].endswith("-01") for unit in plan["workUnits"])
        assert all(unit["scope"].endswith("/billingProfiles/profile") for unit in plan["workUnits"])
        assert all(unit["subscriptions"] is None for unit in plan["workUnits"])
        store.documents[CURRENT] = {"fingerprint": "different"}
        blocked = CostDetailsPipeline(store).resolve_plan({})
        assert blocked["action"] == "fail"
        assert "Flush" in blocked["message"]
