from __future__ import annotations

import copy
import csv
import io
import json
import threading
from datetime import date, datetime, timezone
from unittest.mock import Mock, patch

import pyarrow.parquet as pq
import pytest

from core import settings
from services.cost_details import CostDetailsPipeline, convert_batch, monthly_windows
from storage.cost_details_store import CURRENT, PREFIX, SCHEMA_VERSION, CostDetailsStore


class Store(CostDetailsStore):
    def __init__(self):
        self.documents = {}
        self.parquet = {}
        self.sources = {}

    def get_json(self, name):
        return copy.deepcopy(self.documents.get(name))

    def put_json(self, name, value):
        self.documents[name] = copy.deepcopy(value)

    def read_current(self):
        return self.get_json(CURRENT), None

    def commit_current(self, payload, etag):
        self.put_json(CURRENT, payload)

    def json_page(self, prefix, cursor=None):
        return {"records": [
            copy.deepcopy(value) for key, value in self.documents.items() if key.startswith(prefix)
        ], "cursor": None}

    def retire_step(self, prefix):
        return {"done": True}

    def expire_staging_step(self, generation, cursor=None, **options):
        return {"cursor": None}

    def put_parquet_file(self, name, stream, *, renew=None):
        if renew is not None:
            renew()
        stream.seek(0)
        self.parquet[name] = stream.read()
        return len(self.parquet[name])

    def commit_json(self, name, payload):
        if name not in self.documents:
            self.put_json(name, payload)
        return self.get_json(name)

    def physical_lines(self, name, offset, total):
        stream = io.BytesIO(self.sources[name][offset:total])
        position = offset
        for line in stream:
            position += len(line)
            yield position, line


def _pipeline(store):
    return CostDetailsPipeline(store, check_owner=lambda run_id: None)


def _completion_unit():
    return {"key": "one/2026-11", "sourceId": "one", "source": {"sourceId": "one"},
            "prefix": PREFIX + "runs/new/one/2026-11/", "scope": "/providers/Microsoft.Billing/billingAccounts/one",
            "month": "2026-11", "start": "2026-11-01", "end": "2026-11-30",
            "metric": "AmortizedCost", "generation": "new"}


def test_previous_month_requires_successful_final_refresh_then_freezes():
    snapshots = {"2026-11": {"end": "2026-11-30", "finalizedAt": None}}
    before = monthly_windows(date(2026, 12, 4), 5, snapshots)
    assert [item["month"] for item in before] == ["2026-10", "2026-11", "2026-12"]
    after = monthly_windows(date(2026, 12, 20), 5, snapshots)
    assert after[1]["start"] == "2026-11-01"
    snapshots.update({item["month"]: {**item, "finalizedAt": "2026-12-20"} for item in after[:2]})
    assert [item["month"] for item in monthly_windows(
        date(2026, 12, 21), 5, snapshots,
    )] == ["2026-12"]


def test_month_rollover_leap_year_and_missed_finalization():
    first = monthly_windows(date(2028, 3, 1), 1, {})
    assert first[1] == {"month": "2028-02", "start": "2028-02-01", "end": "2028-02-29"}
    assert first[2]["end"] == "2028-03-01"
    pending = {"2027-12": {"end": "2027-12-30", "finalizedAt": None}}
    repaired = monthly_windows(date(2028, 3, 6), 5, pending)
    assert [item["month"] for item in repaired] == ["2028-01", "2028-02", "2028-03"]
    assert repaired[0]["end"] == "2028-01-31"
    assert repaired[1]["end"] == "2028-02-29"


def _csv(rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["Date", "SubscriptionId", "Quantity", "CostInBillingCurrency", "AdditionalInfo", "Tags", "FutureField"])
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + buffer.getvalue().encode()


def test_conversion_resumes_after_multiline_utf8_record_preserving_all_rows_and_columns():
    store = Store()
    store.sources["raw"] = _csv([
        ["11/01/2026", "SUB-A", "48", "2.5", '{"owner":"pool"}\nnext line', '{"name":"caf\u00e9"}', "one"],
        ["2026-11-02", "sub-a", "24", "1.25", "second", "", "two"],
        ["2026-11-02", "sub-b", "24", "99", "outside scope", "", "three"],
    ])
    raw = store.sources["raw"]
    position = {"offset": 0, "columns": None}
    total_source_rows = 0
    with patch("services.cost_details._FILE_INPUT_BYTES", 1), patch("services.cost_details._BATCH_ROWS", 1):
        while not position.get("done"):
            batch = convert_batch(store, "raw", len(raw), position["offset"], position["columns"], "out")
            total_source_rows += batch["sourceRows"]
            position = batch
    records = [row for data in store.parquet.values() for row in pq.ParquetFile(io.BytesIO(data)).read().to_pylist()]
    assert total_source_rows == 3
    assert len(records) == 3
    assert records[0]["Date"] == date(2026, 11, 1)
    assert records[0]["Quantity"] == 48.0  # Aggregate hours must not be clamped to 24.
    assert records[0]["AdditionalInfo"] == '{"owner":"pool"}\nnext line'
    assert records[0]["Tags"] == '{"name":"caf\u00e9"}'
    assert records[1]["FutureField"] == "two"
    assert records[2]["SubscriptionId"] == "sub-b"
    assert records[2]["CostInBillingCurrency"] == 99.0
    assert all("billing_date=" not in name for name in store.parquet)


def test_conversion_streams_multiple_bounded_row_groups_and_rejects_bad_records():
    store = Store()
    store.sources["raw"] = _csv([["2026-11-01", "s", 1, 2, "", "", ""]] * 9)
    with patch("services.cost_details._BATCH_ROWS", 2):
        result = convert_batch(store, "raw", len(store.sources["raw"]), 0, None, "out")
    assert result["sourceRows"] == 9
    assert result["done"]
    assert result["shards"][0]["rows"] == 9
    assert len(store.parquet) == 1
    file = pq.ParquetFile(io.BytesIO(next(iter(store.parquet.values()))))
    assert [file.metadata.row_group(index).num_rows for index in range(file.num_row_groups)] == [2, 2, 2, 2, 1]
    store.sources["bad"] = b"Date,Quantity\n2026-11-01,1,extra\n"
    with pytest.raises(ValueError, match="header"):
        convert_batch(store, "bad", len(store.sources["bad"]), 0, None, "out")


@pytest.mark.parametrize("group_byte_limit,expected_groups", [(16 * 1024**2, [3, 3, 1]), (1, [1] * 7)])
def test_byte_bounded_parser_coalesces_arrow_batches_without_unbounded_row_groups(
    monkeypatch, group_byte_limit, expected_groups,
):
    store = Store()
    store.sources["raw"] = _csv([["2026-11-01", "s", 1, 2, "", "", ""]] * 7)
    monkeypatch.setattr("services.cost_details._BATCH_BYTES", 1)
    monkeypatch.setattr("services.cost_details._BATCH_ROWS", 3)
    monkeypatch.setattr("services.cost_details._ROW_GROUP_BYTES", group_byte_limit)
    result = convert_batch(store, "raw", len(store.sources["raw"]), 0, None, "out")
    assert result["done"]
    file = pq.ParquetFile(io.BytesIO(next(iter(store.parquet.values()))))
    assert [file.metadata.row_group(index).num_rows for index in range(file.num_row_groups)] == expected_groups


@pytest.mark.parametrize("limit", ["output", "input", "time"])
def test_conversion_closes_at_file_limits_and_resumes_without_row_loss(monkeypatch, limit):
    store = Store()
    raw = _csv([["2026-11-01", "s", 1, -1e-13, "", "", str(index)] for index in range(9)])
    store.sources["raw"] = raw
    monkeypatch.setattr("services.cost_details._BATCH_ROWS", 2)
    if limit == "output":
        monkeypatch.setattr("services.cost_details._FILE_BYTES", 1)
    elif limit == "input":
        monkeypatch.setattr("services.cost_details._FILE_INPUT_BYTES", 1)
    else:
        ticks = iter(range(1000))
        monkeypatch.setattr("services.cost_details.monotonic", lambda: next(ticks))
        monkeypatch.setattr("services.cost_details._FILE_SECONDS", 1)
    position = {"offset": 0, "columns": None}
    checkpoints = []
    while not position.get("done"):
        previous = position["offset"]
        position = convert_batch(store, "raw", len(raw), previous, position["columns"], "out")
        assert position["offset"] > previous
        checkpoints.append(position)
    assert len(checkpoints) == 5
    assert sum(item["sourceRows"] for item in checkpoints) == 9
    records = [row for data in store.parquet.values() for row in pq.ParquetFile(io.BytesIO(data)).read().to_pylist()]
    assert [row["FutureField"] for row in records] == list(map(str, range(9)))
    assert all(row["CostInBillingCurrency"] == -1e-13 for row in records)


@pytest.mark.parametrize("failure", ["late-invalid", "disk-limit", "disk-full", "upload", "ownership"])
def test_failed_streaming_conversion_releases_temp_file_without_checkpoint_or_publication(monkeypatch, failure):
    from tempfile import TemporaryFile

    store = Store()
    unit = _completion_unit()
    raw = _csv([["2026-11-01", "s", 1, 2, "", "", ""]] * 3)
    if failure == "late-invalid":
        raw += b"2026-11-01,extra\n"
    store.sources[unit["prefix"] + "raw/0.csv"] = raw
    monkeypatch.setattr("services.cost_details._BATCH_ROWS", 2)
    opened = []

    def temporary():
        stream = TemporaryFile()
        opened.append(stream)
        if failure == "disk-full":
            stream.close()
            raise OSError("Synthetic disk full")
        return stream

    monkeypatch.setattr("services.cost_details.TemporaryFile", temporary)
    if failure == "disk-limit":
        monkeypatch.setattr("services.cost_details._MAX_FILE_BYTES", 1)
    if failure == "upload":
        store.put_parquet_file = Mock(side_effect=RuntimeError("Synthetic upload failure"))
    pipeline = CostDetailsPipeline(store, check_owner=Mock(
        side_effect=[None, RuntimeError("Ownership lost")] if failure == "ownership" else None,
    ))
    with pytest.raises((ValueError, RuntimeError, OSError)):
        pipeline.convert({"unit": unit, "part": 0, "offset": 0, "total": len(raw)})
    assert opened and all(stream.closed for stream in opened)
    assert store.documents == {}


def test_conversion_retry_with_different_endpoint_keeps_only_winning_checkpoint(monkeypatch):
    store = Store()
    unit = _completion_unit()
    raw = _csv([["2026-11-01", "s", 1, 2, "", "", str(index)] for index in range(6)])
    store.sources[unit["prefix"] + "raw/0.csv"] = raw
    monkeypatch.setattr("services.cost_details._BATCH_ROWS", 2)
    monkeypatch.setattr("services.cost_details._FILE_BYTES", 1)
    request = {"unit": unit, "part": 0, "offset": 0, "total": len(raw)}
    original = store.commit_json
    store.commit_json = Mock(side_effect=RuntimeError("Checkpoint unavailable"))
    with pytest.raises(RuntimeError, match="Checkpoint unavailable"):
        _pipeline(store).convert(request)
    first_blob = next(iter(store.parquet))
    monkeypatch.setattr("services.cost_details._FILE_BYTES", 64 * 1024**2)
    store.commit_json = original
    winner = _pipeline(store).convert(request)
    assert winner["done"]
    assert len(store.parquet) == 2
    assert list(store.parquet)[1] != first_blob
    summary = _pipeline(store).complete_unit({"unit": unit})["summary"]
    assert summary["rows"] == summary["sourceRows"] == 6
    assert summary["shardCount"] == 1
    saved = next(value for key, value in store.documents.items() if "/chunks/" in key)
    assert saved["shards"][0]["blob"] != first_blob
    # A duplicate attempt must return the already committed endpoint.
    assert original(unit["prefix"] + "chunks/0/00000000000000000000.json",
                    {"offset": 1, "shards": []}) == saved


def test_report_receipts_keep_signed_urls_out_of_activity_results():
    store = Store()
    pipeline = _pipeline(store)
    unit = {"prefix": PREFIX + "runs/new/s/2026-11/", "scope": "/subscriptions/s",
            "start": "2026-11-01", "end": "2026-11-30", "metric": "AmortizedCost"}
    private = {"status": "ok", "parts": [{"url": "https://report.blob.core.windows.net/data?sig=secret", "bytes": 3}]}
    with patch("services.cost_details.for_backend_operation"), patch(
        "services.cost_details.client.request_report", return_value=private,
    ) as send:
        assert pipeline.report({"unit": unit}) == {"status": "ok", "partCount": 1, "partBytes": [3]}
        assert pipeline.report({"unit": unit}) == {"status": "ok", "partCount": 1, "partBytes": [3]}
    assert send.call_count == 1
    assert store.documents[unit["prefix"] + "private/report.json"] == private


def _transfer_pipeline(total):
    store = Store()
    store.stage_range = Mock()
    unit = {"generation": "new", "prefix": PREFIX + "runs/new/source/2026-11/"}
    store.put_json(unit["prefix"] + "private/report.json", {
        "parts": [{"url": "https://report.blob.core.windows.net/synthetic", "bytes": total}],
    })
    return store, _pipeline(store), {"unit": unit, "part": 0, "offset": 0}


@pytest.mark.parametrize("concurrency", [2, 4, 8])
def test_parallel_transfer_bounds_work_and_stages_in_order_before_final_commit(monkeypatch, concurrency):
    monkeypatch.setattr("services.cost_details.client.TRANSFER_BYTES", 4)
    monkeypatch.setattr("services.cost_details._DOWNLOAD_CONCURRENCY", concurrency)
    window = 4 * concurrency
    raw = bytes(range(window * 2 - 3))
    store, pipeline, request = _transfer_pipeline(len(raw))
    barrier = threading.Barrier(concurrency)
    finished_events = {offset: threading.Event() for offset in range(0, len(raw), 4)}
    finished = []

    def download(url, offset, total, etag):
        barrier.wait(timeout=5)
        if offset % window < window - 4:
            assert finished_events[offset + 4].wait(timeout=5)
        finished.append(offset)
        finished_events[offset].set()
        return {"status": "ok", "etag": '"same"', "data": raw[offset:offset + 4]}

    with patch("services.cost_details.client.download_range", side_effect=download) as send:
        first = pipeline.transfer(request)
        assert first == {"status": "ok", "offset": window, "total": len(raw), "etag": '"same"', "done": False}
        assert send.call_count == concurrency
        final = pipeline.transfer({**request, "offset": first["offset"], "etag": first["etag"]})
    assert final == {"status": "ok", "offset": len(raw), "total": len(raw), "etag": '"same"', "done": True}
    assert finished == list(reversed(range(0, window, 4))) + list(reversed(range(window, len(raw), 4)))
    assert [call.args[1] for call in store.stage_range.call_args_list] == list(range(0, len(raw), 4))
    assert b"".join(call.args[2] for call in store.stage_range.call_args_list) == raw
    assert all(call.args[3:] == (len(raw), 4) for call in store.stage_range.call_args_list)
    assert all(call.args[3] == '"same"' for call in send.call_args_list[concurrency:])


@pytest.mark.parametrize("responses,expected", [
    ({0: {"status": "ok", "etag": '"same"', "data": b"abcd"},
      4: {"status": "throttled", "retryAfter": 60}}, {"status": "throttled", "retryAfter": 60}),
    ({0: {"status": "throttled", "retryAfter": 30},
      4: {"status": "throttled", "retryAfter": 60}}, {"status": "throttled", "retryAfter": 60}),
    ({0: {"status": "throttled", "retryAfter": 60},
      4: {"status": "error", "error": "Synthetic HTTP 403"}}, {"status": "error", "error": "Synthetic HTTP 403"}),
    ({0: {"status": "ok", "etag": '"same"', "data": b"abcd"},
      4: {"status": "ok", "etag": '"same"', "data": b"efgh"},
      8: {"status": "ok", "etag": '"same"', "data": b"ijkl"},
      12: {"status": "throttled", "retryAfter": 60}}, {"status": "throttled", "retryAfter": 60}),
])
def test_parallel_transfer_failure_does_not_stage_or_advance(monkeypatch, responses, expected):
    monkeypatch.setattr("services.cost_details.client.TRANSFER_BYTES", 4)
    monkeypatch.setattr("services.cost_details._DOWNLOAD_CONCURRENCY", len(responses))
    store, pipeline, request = _transfer_pipeline(4 * len(responses))
    with patch("services.cost_details.client.download_range",
               side_effect=lambda url, offset, total, etag: responses[offset]):
        assert pipeline.transfer(request) == expected
    store.stage_range.assert_not_called()


def test_parallel_transfer_rejects_mixed_etags_before_staging(monkeypatch):
    monkeypatch.setattr("services.cost_details.client.TRANSFER_BYTES", 4)
    store, pipeline, request = _transfer_pipeline(8)
    with patch("services.cost_details.client.download_range",
               side_effect=lambda url, offset, total, etag: {
                   "status": "ok", "etag": str(offset), "data": b"abcd",
               }):
        with pytest.raises(ValueError, match="changed between parallel ranges"):
            pipeline.transfer(request)
    store.stage_range.assert_not_called()


def test_parallel_transfer_retries_same_block_offsets_after_staging_failure(monkeypatch):
    monkeypatch.setattr("services.cost_details.client.TRANSFER_BYTES", 4)
    store, pipeline, request = _transfer_pipeline(8)
    store.stage_range.side_effect = [None, RuntimeError("Synthetic storage failure"), None, None]
    with patch("services.cost_details.client.download_range",
               return_value={"status": "ok", "etag": '"same"', "data": b"abcd"}):
        with pytest.raises(RuntimeError, match="storage failure"):
            pipeline.transfer(request)
        assert pipeline.transfer(request)["offset"] == 8
    assert [call.args[1] for call in store.stage_range.call_args_list] == [0, 4, 0, 4]


def test_parallel_transfer_rechecks_ownership_after_network_wait(monkeypatch):
    monkeypatch.setattr("services.cost_details.client.TRANSFER_BYTES", 4)
    store, _, request = _transfer_pipeline(8)
    pipeline = CostDetailsPipeline(store, check_owner=Mock(
        side_effect=[None, RuntimeError("Operation ownership lost")],
    ))
    with patch("services.cost_details.client.download_range",
               return_value={"status": "ok", "etag": '"same"', "data": b"abcd"}):
        with pytest.raises(RuntimeError, match="ownership lost"):
            pipeline.transfer(request)
    store.stage_range.assert_not_called()


def test_month_replacement_is_atomic_and_removes_absent_old_shards():
    store = Store()
    old = {"key": "s/2026-11", "prefix": PREFIX + "runs/old/s/2026-11/", "month": "2026-11",
           "scope": "/subscriptions/s", "start": "2026-11-01", "end": "2026-11-30", "rows": 100, "shardCount": 3}
    retained = {**old, "key": "s/2026-10", "month": "2026-10", "prefix": PREFIX + "runs/retained/s/2026-10/"}
    store.documents[CURRENT] = {"generation": "new", "snapshots": {old["key"]: old, retained["key"]: retained}}
    pipeline = _pipeline(store)
    assert store.get_json(CURRENT)["snapshots"][old["key"]]["rows"] == 100
    new = {**old, "prefix": PREFIX + "runs/new/s/2026-11/", "rows": 0, "shardCount": 0}
    new["manifest"] = new["prefix"] + "manifest.json"
    manifest = {"schemaVersion": SCHEMA_VERSION, "metric": "AmortizedCost", "summary": new}
    store.put_json(new["manifest"], manifest)
    request = {"plan": {"generation": "new", "metric": "AmortizedCost"}, "summaries": [new]}
    result = pipeline.publish(request)
    active = store.get_json(CURRENT)["snapshots"]
    assert active[old["key"]]["rows"] == 0
    assert active[retained["key"]] == retained
    assert {"prefix": old["prefix"]} in store.get_json(CURRENT)["retired"]
    assert pipeline.publish(request) == result
    assert store.get_json(new["manifest"]) == manifest


def test_empty_report_is_cached_and_published_with_source_month_coverage():
    store = Store()
    pipeline = _pipeline(store)
    unit = _completion_unit()
    with patch("services.cost_details.for_backend_operation"), patch(
        "services.cost_details.client.request_report", return_value={"status": "ok", "parts": []},
    ) as send:
        assert pipeline.report({"unit": unit}) == {"status": "ok", "partCount": 0, "partBytes": []}
        assert pipeline.report({"unit": unit}) == {"status": "ok", "partCount": 0, "partBytes": []}
    assert send.call_count == 1
    completed = pipeline.complete_unit({"unit": unit})
    assert completed["done"]
    pipeline.publish({"plan": {"generation": "new"}, "summaries": [completed["summary"]]})
    snapshot = store.get_json(CURRENT)["snapshots"][unit["key"]]
    assert (snapshot["rows"], snapshot["sourceRows"], snapshot["shardCount"]) == (0, 0, 0)
    assert snapshot["parquetBytes"] == 0
    assert (snapshot["start"], snapshot["end"]) == (unit["start"], unit["end"])
    assert store.parquet == {}


def test_early_month_empty_report_is_refreshed_when_delayed_rows_arrive():
    store = Store()
    pipeline = _pipeline(store)
    unit = {**_completion_unit(), "key": "one/2027-01", "month": "2027-01",
            "start": "2027-01-01", "end": "2027-01-01", "generation": "early",
            "prefix": PREFIX + "runs/early/one/2027-01/"}
    unit["source"] = {"sourceId": unit["sourceId"], "scope": unit["scope"]}
    raw = _csv([["2027-01-01", "sub-a", "24", "1.25", "", "", "delayed"]])

    def payload(requested, status, blobs):
        return json.dumps({"status": status, "manifest": {
            "requestContext": {"requestScope": requested["scope"], "requestBody": {
                "metric": "AmortizedCost",
                "timePeriod": {"start": requested["start"], "end": requested["end"]},
            }},
            "dataFormat": "Csv", "compressData": False, "blobCount": len(blobs),
            "byteCount": sum(blob["byteCount"] for blob in blobs), "blobs": blobs,
        }}).encode()

    with patch("services.cost_details.datetime") as clock, patch(
        "storage.billing_sources_store.BillingSourcesStore",
    ) as config, patch("services.cost_details.for_backend_operation"), patch(
        "clients.cost_details.urllib.request.urlopen",
    ) as send:
        clock.now.return_value = datetime(2027, 1, 1, tzinfo=timezone.utc)
        clock.fromisoformat.side_effect = datetime.fromisoformat
        config.return_value.get.return_value = {"sources": [unit["source"]]}
        response = send.return_value.__enter__.return_value
        response.status, response.headers = 200, {}
        response.read.return_value = payload(unit, "NoDataFound", [])
        assert pipeline.report({"unit": unit})["partCount"] == 0
        assert pipeline.report({"unit": unit})["partCount"] == 0
        assert send.call_count == 1
        empty = pipeline.complete_unit({"unit": unit})["summary"]
        pipeline.publish({"plan": {"generation": "early"}, "summaries": [empty]})
        previous = store.get_json(CURRENT)["snapshots"][unit["key"]]
        assert previous["rows"] == 0 and previous["finalizedAt"] is None

        clock.now.return_value = datetime(2027, 1, 2, tzinfo=timezone.utc)
        plan = pipeline.resolve_plan({"runId": "later"})
        later = next(item for item in plan["workUnits"] if item["month"] == "2027-01")
        assert (later["start"], later["end"]) == ("2027-01-01", "2027-01-02")
        response.read.return_value = payload(later, "Completed", [{
            "blobLink": "https://report.blob.core.windows.net/synthetic", "byteCount": len(raw),
        }])
        assert pipeline.report({"unit": later})["partBytes"] == [len(raw)]
        assert send.call_count == 2
        store.sources[later["prefix"] + "raw/0.csv"] = raw
        assert pipeline.convert({"unit": later, "part": 0, "offset": 0, "total": len(raw)})["done"]
        completed = pipeline.complete_unit({"unit": later})["summary"]
        assert store.get_json(CURRENT)["snapshots"][unit["key"]] == previous
        pipeline.publish({"plan": plan, "summaries": [completed]})

    published = store.get_json(CURRENT)["snapshots"][unit["key"]]
    assert published["rows"] == published["sourceRows"] == 1
    assert published["prefix"] == later["prefix"]
    assert published["finalizedAt"] is None
    table = pq.read_table(io.BytesIO(next(iter(store.parquet.values()))))
    assert table["Date"].to_pylist() == [date(2027, 1, 1)]
    assert table["FutureField"].to_pylist() == ["delayed"]


@pytest.mark.parametrize("result", [
    {"status": "pending", "pollUrl": "https://management.azure.com/synthetic", "retryAfter": 30},
    {"status": "error", "error": "Cost Details report generation failed."},
])
def test_unavailable_report_preserves_committed_data_without_finalizing(result):
    store = Store()
    unit = _completion_unit()
    previous = {**unit, "prefix": PREFIX + "runs/old/one/2026-11/",
                "rows": 12, "shardCount": 1, "finalizedAt": None}
    before = {"schemaVersion": SCHEMA_VERSION, "generation": "new",
              "snapshots": {unit["key"]: previous}, "retired": []}
    store.put_json(CURRENT, before)
    store.parquet[previous["prefix"] + "part.parquet"] = b"previous-data"
    with patch("services.cost_details.for_backend_operation"), patch(
        "services.cost_details.client.request_report", return_value=result,
    ) as send:
        pipeline = _pipeline(store)
        assert pipeline.report({"unit": unit})["status"] == result["status"]
        if result["status"] == "pending":
            assert pipeline.report({"unit": unit})["status"] == "pending"
            assert send.call_args.args[-1] == result["pollUrl"]
    assert store.get_json(CURRENT) == before
    assert store.get_json(unit["prefix"] + "private/report.json") == (
        result if result["status"] == "pending" else None
    )
    assert store.get_json(unit["prefix"] + "manifest.json") is None
    assert store.parquet == {previous["prefix"] + "part.parquet": b"previous-data"}


def test_unverified_empty_response_preserves_snapshot_and_cannot_finalize():
    store = Store()
    unit = _completion_unit()
    previous = {**unit, "prefix": PREFIX + "runs/old/one/2026-11/", "rows": 12,
                "shardCount": 1, "finalizedAt": None}
    before = {"schemaVersion": SCHEMA_VERSION, "generation": "new",
              "snapshots": {unit["key"]: previous}, "retired": []}
    store.put_json(CURRENT, before)
    store.parquet[previous["prefix"] + "part.parquet"] = b"previous-data"
    with patch("services.cost_details.for_backend_operation"), patch(
        "clients.cost_details.urllib.request.urlopen",
    ) as send:
        send.return_value.__enter__.return_value.status = 204
        with pytest.raises(ValueError, match="HTTP 204.*manifest"):
            _pipeline(store).report({"unit": unit})
    assert store.get_json(CURRENT) == before
    assert store.get_json(unit["prefix"] + "private/report.json") is None
    assert store.parquet == {previous["prefix"] + "part.parquet": b"previous-data"}


@pytest.mark.parametrize("sizes,expected", [
    (([100, 0], [250]), 350),
    (([0], [0]), 0),
    (([], []), 0),
])
def test_completion_totals_parquet_bytes_across_pages_and_retries(sizes, expected):
    store = Store()
    pipeline = _pipeline(store)
    unit = _completion_unit()
    pages = []
    for page_index, values in enumerate(sizes):
        shards = [{"blob": f"parquet/{page_index}-{index}", "rows": 1, "bytes": value}
                  for index, value in enumerate(values)]
        pages.append({"records": [{"sourceRows": len(shards), "shards": shards}],
                      "cursor": "next" if page_index == 0 else None})
    store.json_page = Mock(side_effect=lambda prefix, cursor=None: pages[0 if cursor is None else 1])
    first_request = {"unit": unit}
    first = pipeline.complete_unit(first_request)
    assert not first["done"]
    assert pipeline.complete_unit(first_request) == first
    final_request = {"unit": unit, "position": first["position"]}
    original_write = store.put_json
    fail_manifest = True

    def write(name, value):
        nonlocal fail_manifest
        if name == unit["prefix"] + "manifest.json" and fail_manifest:
            fail_manifest = False
            raise RuntimeError("Synthetic manifest write failure")
        original_write(name, value)

    with patch.object(store, "put_json", side_effect=write):
        with pytest.raises(RuntimeError, match="manifest write failure"):
            pipeline.complete_unit(final_request)
        completed = pipeline.complete_unit(final_request)
    assert completed["summary"]["parquetBytes"] == expected
    assert completed["summary"]["rows"] == sum(map(len, sizes))
    assert store.get_json(completed["summary"]["manifest"])["summary"] == completed["summary"]
    store.json_page.reset_mock()
    assert pipeline.complete_unit(final_request) == completed
    store.json_page.assert_not_called()
    pipeline.publish({"plan": {"generation": "new"}, "summaries": [completed["summary"]]})
    assert store.get_json(CURRENT)["snapshots"][unit["key"]]["parquetBytes"] == expected


def test_conversion_activity_is_idempotent_after_checkpoint():
    store = Store()
    pipeline = _pipeline(store)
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


def test_plan_uses_enabled_billing_sources_without_app_scope_or_lag(monkeypatch):
    monkeypatch.setenv("COST_DETAILS_FINALIZATION_DAY", "5")
    monkeypatch.setenv("COST_FINALIZATION_LAG_DAYS", "2")
    store = Store()
    source = {"sourceId": "source", "scope": "/providers/Microsoft.Billing/billingAccounts/account",
              "agreementType": "EnterpriseAgreement", "displayName": "Synthetic"}
    with patch("storage.billing_sources_store.BillingSourcesStore") as config, patch(
        "services.cost_details.for_backend_operation",
    ) as identity, patch("services.cost_details.datetime") as clock:
        # Already the next day in Europe: the plan must end on the UTC date.
        clock.now.return_value = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc)
        config.return_value.get.return_value = {"sources": [source]}
        plan = _pipeline(store).resolve_plan({"runId": "run"})
        clock.now.assert_called_with(timezone.utc)
        assert len(plan["workUnits"]) == 3
        assert all(unit["start"].endswith("-01") for unit in plan["workUnits"])
        assert all(unit["scope"] == source["scope"] for unit in plan["workUnits"])
        assert all("subscriptions" not in unit for unit in plan["workUnits"])
        assert plan["workUnits"][-1]["end"] == "2026-12-23"
        identity.assert_not_called()
        assert _pipeline(store).resolve_plan({"runId": "run"}) == plan


@pytest.mark.parametrize("value", ["1", "-1", "invalid", "2.5"])
def test_retention_rejects_invalid_overrides(monkeypatch, value):
    monkeypatch.setenv("COST_DETAILS_RETENTION_MONTHS", value)
    with pytest.raises(ValueError, match="at least 2"):
        settings.cost_details_retention_months()


def test_retention_override_and_year_rollover():
    windows = monthly_windows(date(2027, 1, 5), 5, {}, 3)
    assert [item["month"] for item in windows] == ["2026-10", "2026-11", "2026-12", "2027-01"]


def test_unsupported_history_is_explicit_and_never_silently_truncated(monkeypatch):
    monkeypatch.setenv("COST_DETAILS_RETENTION_MONTHS", "14")
    store = Store()
    with patch("storage.billing_sources_store.BillingSourcesStore") as config:
        config.return_value.get.return_value = {"sources": [{"sourceId": "one"}]}
        with pytest.raises(ValueError, match="13-month history limit"):
            _pipeline(store).resolve_plan({"runId": "run"})
    assert settings.cost_details_retention_months() == 14
    assert store.documents == {}


def test_stale_publisher_cannot_replace_newer_snapshot():
    store = Store()
    store.documents[CURRENT] = {"generation": "newer", "snapshots": {}}
    with pytest.raises(ValueError, match="Stale"):
        _pipeline(store).publish({"plan": {"generation": "old"}, "summaries": []})


@pytest.mark.parametrize("targets,remaining", [
    (None, set()),
    (["one"], {"two/2026-10", "two/2026-11"}),
    (["one/2026-11", "two"], {"one/2026-10"}),
])
def test_flush_unpublishes_only_targets_and_never_uses_billing_identity(targets, remaining):
    store = Store()
    store.documents[CURRENT] = {"schemaVersion": SCHEMA_VERSION, "snapshots": {
        f"{source}/{month}": {"sourceId": source, "prefix": f"{PREFIX}runs/run/{source}/{month}/"}
        for source in ("one", "two") for month in ("2026-10", "2026-11")
    }}
    with patch("services.cost_details.for_backend_operation") as identity:
        result = _pipeline(store).flush({"runId": "flush", **({"targets": targets} if targets else {})})
    assert set(store.get_json(CURRENT)["snapshots"]) == remaining
    assert result["dataRemoved"]
    identity.assert_not_called()


def test_unknown_flush_selection_deletes_nothing():
    store = Store()
    current = {"schemaVersion": SCHEMA_VERSION, "snapshots": {"one/2026-11": {"sourceId": "one", "prefix": "x"}}}
    store.documents[CURRENT] = current
    with pytest.raises(ValueError, match="Unknown"):
        _pipeline(store).flush({"runId": "flush", "sourceId": "one"})
    assert store.get_json(CURRENT) == current


def test_stored_data_is_described_by_source_then_month():
    def entry(source, month, end, size):
        return {"sourceId": source, "source": {"displayName": source.title(), "displayId": source + "-id"},
                "month": month, "start": month + "-01", "end": end, "parquetBytes": size, "updatedAt": end}
    store = Store()
    store.documents[CURRENT] = {"schemaVersion": SCHEMA_VERSION, "snapshots": {
        "two/2026-11": entry("two", "2026-11", "2026-11-30", 5),
        "one/2026-12": entry("one", "2026-12", "2026-12-15", 2),
        "one/2026-10": entry("one", "2026-10", "2026-10-31", 1),
    }}
    assert _pipeline(store).flush_targets() == [
        {"id": "one", "label": "One", "description": "one-id", "bytes": 3, "children": [
            {"id": "one/2026-10", "label": "October 2026", "bytes": 1},
            {"id": "one/2026-12", "label": "December 2026", "bytes": 2},
        ]},
        {"id": "two", "label": "Two", "description": "two-id", "bytes": 5, "children": [
            {"id": "two/2026-11", "label": "November 2026", "bytes": 5},
        ]},
    ]
    data = _pipeline(store).source_data()["one"]
    assert data["coverage"] == [{"start": "2026-10-01", "end": "2026-10-31", "bytes": 1},
                                {"start": "2026-12-01", "end": "2026-12-15", "bytes": 2}]
    assert (data["bytes"], data["lastUpdated"]) == (3, "2026-12-15")
    store.documents[CURRENT]["schemaVersion"] = 0
    with pytest.raises(ValueError, match="Flush all sources"):
        _pipeline(store).flush_targets()


def test_retention_expires_disabled_sources_without_billing_access_and_preserves_retained_months():
    store = Store()
    expired = {"end": "2026-10-31", "prefix": PREFIX + "runs/old/disabled/2026-10/"}
    retained = {"end": "2026-11-30", "prefix": PREFIX + "runs/old/disabled/2026-11/"}
    store.documents[CURRENT] = {"schemaVersion": SCHEMA_VERSION, "snapshots": {"old": expired, "retained": retained}}
    with patch("storage.billing_sources_store.BillingSourcesStore") as config, patch(
        "services.cost_details.datetime",
    ) as clock, patch("services.cost_details.for_backend_operation") as identity:
        config.return_value.get.return_value = {"sources": []}
        clock.now.return_value = datetime(2027, 1, 6, tzinfo=timezone.utc)
        plan = _pipeline(store).resolve_plan({"runId": "maintenance"})
    assert plan["workUnits"] == []
    assert store.get_json(CURRENT)["snapshots"] == {"retained": retained}
    assert store.get_json(CURRENT)["retired"] == [{"prefix": expired["prefix"]}]
    identity.assert_not_called()


def test_failed_pointer_publication_preserves_previous_snapshot_and_finalization():
    store = Store()
    old = {"key": "one/2026-11", "prefix": PREFIX + "runs/old/one/2026-11/", "finalizedAt": None}
    previous = {"generation": "new", "snapshots": {old["key"]: old}}
    store.documents[CURRENT] = previous
    new = {**old, "prefix": PREFIX + "runs/new/one/2026-11/", "month": "2026-11",
           "start": "2026-11-01", "end": "2026-11-30",
           "manifest": PREFIX + "runs/new/one/2026-11/manifest.json"}
    store.put_json(new["manifest"], {"schemaVersion": SCHEMA_VERSION, "metric": "AmortizedCost", "summary": new})
    with patch.object(store, "commit_current", side_effect=RuntimeError("Synthetic storage failure")):
        with pytest.raises(RuntimeError, match="storage failure"):
            _pipeline(store).publish({
                "plan": {"generation": "new"},
                "summaries": [new],
            })
    assert store.get_json(CURRENT) == previous


@pytest.mark.parametrize("published_day,finalized", [(4, False), (5, True), (6, True)])
def test_finalization_uses_actual_successful_publication_time_not_planning_time(monkeypatch, published_day, finalized):
    monkeypatch.setenv("COST_DETAILS_FINALIZATION_DAY", "5")
    store = Store()
    summary = {"key": "one/2026-11", "prefix": PREFIX + "runs/new/one/2026-11/", "month": "2026-11",
               "start": "2026-11-01", "end": "2026-11-30",
               "manifest": PREFIX + "runs/new/one/2026-11/manifest.json"}
    store.put_json(summary["manifest"], {"schemaVersion": SCHEMA_VERSION, "metric": "AmortizedCost", "summary": summary})
    published = datetime(2026, 12, published_day, 1, 2, tzinfo=timezone.utc)
    with patch("services.cost_details.datetime") as clock:
        clock.now.return_value = published
        _pipeline(store).publish({"plan": {"generation": "new"}, "summaries": [summary]})
    committed = store.get_json(CURRENT)["snapshots"][summary["key"]]
    assert committed["finalizedAt"] == (published.isoformat() if finalized else None)
    assert committed["finalizationReason"] == ("calendar-policy" if finalized else None)


@pytest.mark.parametrize("operation", ["resolve_plan", "flush", "publish", "finish"])
def test_stale_activity_is_rejected_before_any_storage_access(operation):
    store = Store()
    with patch.object(store, "read_current") as read:
        check = Mock(side_effect=RuntimeError("Operation ownership lost"))
        pipeline = CostDetailsPipeline(store, check_owner=check)
        with pytest.raises(RuntimeError, match="ownership lost"):
            getattr(pipeline, operation)({"runId": "old", "plan": {"generation": "old"}})
        read.assert_not_called()
