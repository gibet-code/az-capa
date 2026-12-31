from __future__ import annotations

import csv
import io
import os
import random
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tempfile import TemporaryFile
from unittest.mock import patch

import pyarrow.parquet as pq
import pyarrow as pa
import pytest
from azure.core.credentials import AzureNamedKeyCredential
from azure.storage.blob import BlobServiceClient

from services.cost_details import CostDetailsPipeline
from storage.cost_details_store import CURRENT, PREFIX, CostDetailsStore


def test_large_disk_backed_parquet_block_upload_against_azurite():
    endpoint = os.getenv("COST_DETAILS_TEST_BLOB_ENDPOINT")
    if not endpoint:
        pytest.skip("Set COST_DETAILS_TEST_BLOB_ENDPOINT to an isolated local Azurite endpoint.")
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("This test accepts only a loopback Azurite endpoint.")
    emulator = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true", api_version="2023-11-03")
    credential = AzureNamedKeyCredential(emulator.credential.account_name, emulator.credential.account_key)
    service = BlobServiceClient(endpoint, credential=credential, api_version="2023-11-03")
    container = service.get_container_client("billing-test-" + uuid.uuid4().hex)
    container.create_container()
    try:
        store = CostDetailsStore()
        store._cached_container = container
        generator = random.Random(0)
        expected = pa.table({"Evidence": [generator.randbytes(1024) for _ in range(3072)]})
        with TemporaryFile() as stream:
            pq.write_table(expected, stream, compression="snappy")
            length = stream.tell()
            assert length > 2 * 1024**2
            assert store.put_parquet_file("large.parquet", stream) == length
        properties = container.get_blob_client("large.parquet").get_blob_properties()
        assert properties.size == length
        assert properties.content_settings.content_type == "application/vnd.apache.parquet"
        with store.open_parquet("large.parquet", lambda: None) as file:
            assert file.read().equals(expected)
    finally:
        container.delete_container()


def test_stream_transfer_conversion_and_publication_against_azurite(monkeypatch):
    monkeypatch.setattr("clients.billing_reports.TRANSFER_BYTES", 8 * 1024 * 1024)
    endpoint = os.getenv("COST_DETAILS_TEST_BLOB_ENDPOINT")
    if not endpoint:
        pytest.skip("Set COST_DETAILS_TEST_BLOB_ENDPOINT to an isolated local Azurite endpoint.")
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("This test accepts only a loopback Azurite endpoint.")
    emulator = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true", api_version="2023-11-03")
    credential = AzureNamedKeyCredential(emulator.credential.account_name, emulator.credential.account_key)
    service = BlobServiceClient(endpoint, credential=credential, api_version="2023-11-03")
    container = service.get_container_client("billing-test-" + uuid.uuid4().hex)
    container.create_container()
    store = CostDetailsStore()
    store._cached_container = container
    pipeline = CostDetailsPipeline(store, check_owner=lambda run_id: None)
    source = io.StringIO(newline="")
    writer = csv.writer(source)
    writer.writerow(["Date", "SubscriptionId", "Quantity", "Cost", "AdditionalInfo", "Tags"])
    info = '{"pool":"test","padding":"' + "x" * 800 + '"}'
    for index in range(12_000):
        writer.writerow([f"11/0{1 + index % 2}/2026", "sub", 1, 0.1, info, '{"purpose":"synthetic"}'])
    raw = source.getvalue().encode()
    ranges = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.headers.get("Authorization") is None
            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            ranges.append((start, end))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(raw)}")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("ETag", '"synthetic-report"')
            self.end_headers()
            self.wfile.write(raw[start:end + 1])

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        unit = {
            "key": "scope/2026-11", "scope": "/subscriptions/sub", "month": "2026-11",
            "start": "2026-11-01", "end": "2026-11-30", "finalizedAt": "2026-12-05",
            "prefix": PREFIX + "runs/synthetic/scope/2026-11/", "subscriptions": None,
            "metric": "AmortizedCost",
            "sourceId": "scope", "source": {"sourceId": "scope", "displayName": "Synthetic"},
            "generation": "synthetic",
        }
        store.put_json(unit["prefix"] + "private/report.json", {
            "status": "ok", "parts": [{"url": f"http://127.0.0.1:{server.server_port}/source.csv", "bytes": len(raw)}],
        })
        position = {"offset": 0}
        while not position.get("done"):
            request = {"unit": unit, "part": 0, "offset": position["offset"], "etag": position.get("etag")}
            position = pipeline.transfer(request)
        assert len(ranges) >= 2
        pipeline.transfer(request)  # Retry the final committed block.
        converted = {"offset": 0}
        while not converted.get("done"):
            converted = pipeline.convert({
                "unit": unit, "part": 0, "offset": converted["offset"],
                "columns": converted.get("columns"), "total": len(raw),
            })
        summary = pipeline.complete_unit({"unit": unit})["summary"]
        assert summary["rows"] == 12_000
        assert 1 <= summary["shardCount"] <= 4
        manifest = store.get_json(summary["manifest"])
        count = 0
        for page in store.json_page(manifest["pagePrefix"])["records"]:
            for shard in page["shards"]:
                data = container.get_blob_client(shard["blob"]).download_blob().readall()
                file = pq.ParquetFile(io.BytesIO(data))
                for batch in file.iter_batches(columns=["AdditionalInfo"], batch_size=1024):
                    assert set(batch.column(0).to_pylist()) == {info}
                    count += batch.num_rows
        assert count == 12_000
        published = pipeline.publish({
            "plan": {"generation": "synthetic", "fingerprint": "test", "metric": "AmortizedCost"},
            "summaries": [summary],
        })
        for prefix in [unit["prefix"] + suffix for suffix in ("raw/", "private/", "chunks/")]:
            while not pipeline.cleanup({"prefix": prefix})["done"]:
                pass
        pipeline.finish({})
        assert store.get_json(CURRENT)["snapshots"][unit["key"]]["rows"] == 12_000
        assert not list(container.list_blobs(name_starts_with=unit["prefix"] + "raw/"))
        container.get_blob_client("unrelated.txt").upload_blob(b"not collector data")
        flush_request = {"runId": "flush", "targets": ["scope"]}
        with store.pin_snapshot(summary["manifest"]):
            flushed = pipeline.flush(flush_request)
            assert flushed["cleanupPending"]
            assert store.get_json(CURRENT)["snapshots"] == {}
            assert container.get_blob_client(summary["manifest"]).exists()
        flush_request["cursor"] = flushed["cursor"]
        while True:
            flushed = pipeline.flush(flush_request)
            if flushed["done"]:
                break
            flush_request["cursor"] = flushed["cursor"]
        assert not container.get_blob_client(summary["manifest"]).exists()
        assert container.get_blob_client("unrelated.txt").download_blob().readall() == b"not collector data"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
        container.delete_container()


@pytest.mark.parametrize("target", [None, "one", "one/2026-11"])
def test_incomplete_uploads_are_flushed_and_expired_without_touching_active_or_unrelated_data(target):
    endpoint = os.getenv("COST_DETAILS_TEST_BLOB_ENDPOINT")
    if not endpoint:
        pytest.skip("Set COST_DETAILS_TEST_BLOB_ENDPOINT to an isolated local Azurite endpoint.")
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("This test accepts only a loopback Azurite endpoint.")
    emulator = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true", api_version="2023-11-03")
    credential = AzureNamedKeyCredential(emulator.credential.account_name, emulator.credential.account_key)
    service = BlobServiceClient(endpoint, credential=credential, api_version="2023-11-03")
    container = service.get_container_client("billing-test-" + uuid.uuid4().hex)
    container.create_container()
    try:
        store = CostDetailsStore()
        store._cached_container = container
        pipeline = CostDetailsPipeline(store, check_owner=lambda run_id: None)
        uploads = {source: f"{PREFIX}runs/abandoned/{source}/2026-11/raw/0.csv" for source in ("one", "two")}
        active_prefix = f"{PREFIX}runs/flush/one/2026-11/"
        active = active_prefix + "raw/0.csv"
        unrelated = "unrelated/raw.csv"
        for name in (*uploads.values(), active, unrelated):
            store.stage_range(name, 0, b"abcd", 8, 4)
        assert not list(container.list_blobs())
        assert len(list(container.list_blobs(include=["uncommittedblobs"]))) == 4
        request = {"runId": "flush", **({"targets": [target]} if target else {})}
        while True:
            result = pipeline.flush(request)
            if result["done"]:
                break
            request["cursor"] = result["cursor"]
        remaining = {blob.name for blob in container.list_blobs(include=["uncommittedblobs"])}
        expected = {CURRENT, active, unrelated}
        if target:
            expected.add(uploads["two"])
        assert remaining == expected

        orphan = f"{PREFIX}runs/orphan/disabled/2026-11/raw/0.csv"
        store.stage_range(orphan, 0, b"abcd", 8, 4)
        # Advance only the cleanup clock; no emulator metadata or blob contents are changed.
        with patch("storage.cost_details_store.datetime") as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(hours=49)
            cursor = None
            while True:
                result = store.expire_staging_step("flush", cursor)
                cursor = result["cursor"]
                if cursor is None:
                    break
        assert {blob.name for blob in container.list_blobs(include=["uncommittedblobs"])} == {
            CURRENT, active, unrelated,
        }
        assert store.delete_step(active_prefix) == {"deleted": 1, "done": False}
        assert store.delete_step(active_prefix) == {"deleted": 0, "done": True}
        assert container.get_blob_client(CURRENT).exists()
        assert unrelated in {blob.name for blob in container.list_blobs(include=["uncommittedblobs"])}
    finally:
        container.delete_container()
