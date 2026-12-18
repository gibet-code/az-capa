"""Opt-in real Functions/Durable flow with synthetic billing and isolated local stores."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

import pytest


_APP = r'''
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
import azure.functions as func
import azure.durable_functions as df
from services import cost_details
from services.cost_details_projection_loader import CostDetailsProjectionLoader
from storage.cost_details_config_store import CostDetailsConfigStore
from functions.cost_details_bp import bp
from functions.cost_details_projection_bp import bp as projection_bp
from functions._durable import DurableClientAdapter
from services.data_collection.dispatcher import DataCollectionDispatcher

RAW = (b"Date,SubscriptionId,ResourceId,Quantity,UnitOfMeasure,CostInBillingCurrency,BillingCurrency,"
       b"PricingModel,ChargeType,MeterCategory,FutureField\n"
       b"2026-11-01,outside,/SUBSCRIPTIONS/outside/VM,1,1 Hour,-0.01,USD,Spot,Usage,Virtual Machines,preserved\n"
       b"2026-11-01,,,0,,0,USD,OnDemand,Refund,Financial,financial\n"
       b"2026-11-01,outside,/SUBSCRIPTIONS/outside/VM,1,1 Hour,-0.01,USD,Spot,Usage,Virtual Machines,preserved\n")
cost_details.client.TRANSFER_BYTES = 16
first_ranges = threading.Barrier(cost_details._DOWNLOAD_CONCURRENCY)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        start, end = map(int, self.headers["Range"][6:].split("-"))
        if start < cost_details._DOWNLOAD_CONCURRENCY * cost_details.client.TRANSFER_BYTES:
            first_ranges.wait(timeout=10)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(RAW)}")
        self.send_header("Content-Length", str(end-start+1))
        self.send_header("ETag", '"synthetic"')
        self.end_headers()
        self.wfile.write(RAW[start:end+1])
    def log_message(self, *args):
        pass

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
SOURCES = [{"sourceId": key, "scope": "/providers/Microsoft.Billing/billingAccounts/" + key,
            "agreementType": "EnterpriseAgreement", "displayName": key} for key in ("synthetic", "empty", "denied")]
CostDetailsConfigStore.read = lambda self: {"revision": 0, "sources": SOURCES}
cost_details.for_backend_operation = lambda: SimpleNamespace(get_token=lambda: "synthetic")
REPORT_CALLS = 0
request_report = cost_details.client.request_report
def report(scope, token, start, end, metric, poll_url=None):
    global REPORT_CALLS
    REPORT_CALLS += 1
    assert metric == "AmortizedCost"
    if scope.endswith("/denied"):
        return {"status": "error", "error": "Synthetic billing HTTP 403."}
    if scope.endswith("/empty"):
        payload = {"status": "NoDataFound", "manifest": {
            "dataFormat": "Csv", "compressData": False, "blobCount": 1, "byteCount": 0,
            "blobs": [{"blobLink": "https://report.blob.core.windows.net/empty", "byteCount": 0}],
            "requestContext": {"requestScope": scope, "requestBody": {
                "metric": metric, "timePeriod": {"start": start + "T00:00:00", "end": end + "T00:00:00"},
            }},
        }}
        class Response(io.BytesIO):
            status = 200
            headers = {}
        with patch("clients.cost_details.urllib.request.urlopen",
                   return_value=Response(json.dumps(payload).encode())):
            return request_report(scope, token, start, end, metric,
                                  "https://management.azure.com/synthetic-operation")
    return {"status": "ok", "parts": [{"url": f"http://127.0.0.1:{server.server_port}/source.csv", "bytes": len(RAW)}]}
cost_details.client.request_report = report
app = df.DFApp(http_auth_level=func.AuthLevel.ANONYMOUS)
app.register_functions(bp)
app.register_functions(projection_bp)
dispatcher = DataCollectionDispatcher()

@app.route(route="test/projection/start/{action}", methods=["POST"])
@app.durable_client_input(client_name="client")
async def projection_start(req: func.HttpRequest, client):
    result = await dispatcher.start(DurableClientAdapter(client), "cost_details_projection",
                                    req.route_params["action"], "manual")
    return func.HttpResponse(json.dumps({"status": result.status, "instanceId": result.instance_id}),
                             mimetype="application/json")

@app.route(route="test/projection/data", methods=["GET"])
async def projection_data(req: func.HttpRequest):
    from datetime import date
    with CostDetailsProjectionLoader().open(date(2026, 1, 1), date(2026, 12, 31)) as read:
        rows, sources = 0, set()
        for batch in read.batches():
            rows += batch.records.num_rows
            sources.add(batch.snapshot.source_id)
        metadata = read.metadata
        result = {
            "hasData": read.available, "loadedRows": rows,
            "snapshotCount": len(metadata.snapshots) if metadata else 0,
            "enabledSourceIds": list(metadata.enabled_source_ids) if metadata else [],
            "rowSources": sorted(sources),
        }
    return func.HttpResponse(json.dumps(result), mimetype="application/json")

@app.route(route="test/projection/history", methods=["GET"])
@app.durable_client_input(client_name="client")
async def projection_history(req: func.HttpRequest, client):
    result = await dispatcher.run_history(DurableClientAdapter(client), "cost_details_projection")
    return func.HttpResponse(json.dumps(result, default=str), mimetype="application/json")

@app.route(route="test/start/{action}", methods=["POST"])
@app.durable_client_input(client_name="client")
async def start(req: func.HttpRequest, client):
    operation = req.get_json()
    result = await dispatcher.start(DurableClientAdapter(client), "cost_details", req.route_params["action"],
                                    "manual", operation_input=operation)
    return func.HttpResponse(json.dumps({"status": result.status, "instanceId": result.instance_id}),
                             mimetype="application/json")

@app.route(route="test/status/{instance}", methods=["GET"])
@app.durable_client_input(client_name="client")
async def status(req: func.HttpRequest, client):
    result = await client.get_status(req.route_params["instance"])
    return func.HttpResponse(json.dumps(result.to_json()), mimetype="application/json")

@app.route(route="test/data", methods=["GET"])
async def data(req: func.HttpRequest):
    return func.HttpResponse(json.dumps({**cost_details.pipeline.status({}), "billingCalls": REPORT_CALLS}, default=str),
                             mimetype="application/json")

@app.activity_trigger(input_name="payload")
def record_run_outcome(payload: dict):
    dispatcher.record_outcome(payload["pipeline"], payload["instanceId"], payload["outcome"], payload.get("summary"))
'''


def _http(url, data=None):
    request = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def test_real_durable_partial_publication_progress_and_targeted_flush(tmp_path):
    endpoint = os.getenv("COST_DETAILS_TEST_BLOB_ENDPOINT")
    if os.getenv("COST_DETAILS_DURABLE_TEST") != "1" or not endpoint:
        pytest.skip("Set COST_DETAILS_DURABLE_TEST=1 and COST_DETAILS_TEST_BLOB_ENDPOINT for local Durable validation.")
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("Durable validation accepts only loopback Azurite.")
    from azure.storage.blob import BlobLeaseClient, BlobServiceClient
    from azure.data.tables import TableServiceClient
    from azure.storage.queue import QueueServiceClient

    root = Path(__file__).resolve().parents[2]
    unique = "cdtest" + uuid.uuid4().hex[:12]
    emulator = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true", api_version="2023-11-03")
    port = int(endpoint.split(":")[2].split("/")[0])
    connection = (f"DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey={emulator.credential.account_key};"
                  f"BlobEndpoint={endpoint};QueueEndpoint=http://127.0.0.1:{port+1}/devstoreaccount1;"
                  f"TableEndpoint=http://127.0.0.1:{port+2}/devstoreaccount1;")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        http_port = listener.getsockname()[1]
    (tmp_path / "function_app.py").write_text(f"import sys\nsys.path.insert(0, {str(root)!r})\n" + _APP)
    (tmp_path / "host.json").write_text(json.dumps({
        "version": "2.0", "extensionBundle": {"id": "Microsoft.Azure.Functions.ExtensionBundle", "version": "[4.*, 5.0.0)"},
        "extensions": {"http": {"routePrefix": ""}, "durableTask": {
            "hubName": unique, "storageProvider": {
                "maxQueuePollingInterval": "00:00:01", "useTablePartitionManagement": False,
            },
        }},
    }))
    table_names = {key: unique + suffix for key, suffix in (
        ("SCHEDULER_RUN_STATE_TABLE_NAME", "RunState"), ("SCHEDULER_RUN_HISTORY_TABLE_NAME", "RunHistory"),
        ("SCHEDULER_CONFIG_TABLE_NAME", "Config"), ("FEATURE_ACTIVATION_TABLE_NAME", "Features"),
    )}
    environment = {
        **os.environ, **table_names, "AzureWebJobsStorage": connection, "FUNCTIONS_WORKER_RUNTIME": "python",
        "AZ_CAPACITY_LOCAL_DEVELOPMENT": "true", "COST_DETAILS_BLOB_CONTAINER": unique,
        "PYTHONPATH": str(tmp_path) + os.pathsep + str(root),
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "VIRTUAL_ENV": sys.prefix,
        "AzureWebJobsScriptRoot": str(tmp_path),
        "AzureWebJobs.data_collection_dispatch.Disabled": "true",
        "DATA_COLLECTION_DISPATCH_SCHEDULE": "0 0 0 1 1 *",
        "COST_DETAILS_RETENTION_MONTHS": "2", "COST_DETAILS_FINALIZATION_DAY": "5",
        "AzureWebJobsSecretStorageType": "files",
        "languageWorkers__python__defaultExecutablePath": sys.executable,
        "FUNCTIONS_WORKER_RUNTIME_VERSION": f"{sys.version_info.major}.{sys.version_info.minor}",
    }
    log_path = tmp_path / "host.log"
    process = None
    try:
        with log_path.open("w") as log:
            process = subprocess.Popen([shutil.which("func"), "start", "--python", "--verbose", "--port", str(http_port)],
                                       cwd=tmp_path, env=environment, stdout=log, stderr=subprocess.STDOUT)
        base = f"http://127.0.0.1:{http_port}"
        deadline = time.monotonic() + 120
        while True:
            try:
                _http(base + "/test/data")
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("Isolated Functions host did not become ready:\n" + log_path.read_text()[-8000:])
                time.sleep(1)

        def run(action, operation, *, projection=False):
            route = "/test/projection/start/" if projection else "/test/start/"
            started = _http(base + route + action, operation)
            assert started["status"] == "started", started
            deadline = time.monotonic() + 180
            progress = []
            while time.monotonic() < deadline:
                status = _http(base + "/test/status/" + started["instanceId"])
                progress.append(status.get("customStatus"))
                if status["runtimeStatus"] in {"Completed", "Failed", "Terminated"}:
                    assert status["runtimeStatus"] == "Completed", status
                    return status, progress
                time.sleep(.5)
            pytest.fail("Synthetic Durable operation timed out:\n" + log_path.read_text()[-8000:])

        result, progress = run("refresh", {})
        assert result["output"]["status"] == "partial", result
        assert sum(item["status"] == "completed" for item in result["output"]["outcomes"]) == 6
        assert sum(item["status"] == "failed" for item in result["output"]["outcomes"]) == 3
        detail = _http(base + "/test/data")
        assert detail["rowCount"] == 9
        assert all(item["sourceId"] in {"synthetic", "empty"} for item in detail["snapshots"])
        empty = [item for item in detail["snapshots"] if item["sourceId"] == "empty"]
        assert len(empty) == 3
        assert all(item["rows"] == item["sourceRows"] == item["shardCount"] == 0 for item in empty)
        assert result["customStatus"]["complete"] < 1
        projected, _ = run("refresh", {}, projection=True)
        assert projected["output"]["status"] == "completed", projected
        projection_data = _http(base + "/test/projection/data")
        assert projection_data["loadedRows"] == 6
        assert projection_data["snapshotCount"] == 6
        assert set(projection_data["enabledSourceIds"]) == {"synthetic", "empty", "denied"}
        assert projection_data["rowSources"] == ["synthetic"]
        unchanged, _ = run("refresh", {}, projection=True)
        assert unchanged["output"]["status"] == "no_work"
        assert _http(base + "/test/projection/history")["runs"][0]["status"] == "no_work"
        assert _http(base + "/test/projection/history")["runs"][0]["progress"]["complete"] is None
        builder_flush, _ = run("flush", {}, projection=True)
        assert builder_flush["output"]["status"] == "completed"
        assert not _http(base + "/test/projection/data")["hasData"]
        assert _http(base + "/test/data")["rowCount"] == 9
        run("refresh", {}, projection=True)
        flushed, _ = run("flush", {"sourceId": "synthetic"})
        assert flushed["output"]["status"] == "completed", flushed
        assert _http(base + "/test/data")["snapshotCount"] == 3
        assert _http(base + "/test/projection/data")["loadedRows"] == 6
        run("refresh", {}, projection=True)
        assert _http(base + "/test/projection/data")["loadedRows"] == 0
        assert _http(base + "/test/projection/data")["snapshotCount"] == 3
        full, _ = run("flush", {})
        assert full["output"]["status"] == "completed", full
        assert _http(base + "/test/data")["snapshotCount"] == 0
        assert _http(base + "/test/data")["billingCalls"] == detail["billingCalls"] == 9
    finally:
        if process is not None and process.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["powershell", "-NoProfile", "-Command",
                                "function StopTree([int]$processId) { "
                                "Get-CimInstance Win32_Process | Where-Object ParentProcessId -eq $processId | "
                                "ForEach-Object { StopTree $_.ProcessId }; "
                                "Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue }; "
                                f"StopTree {process.pid}"],
                               capture_output=True, timeout=30)
            else:
                process.terminate()
            process.wait(timeout=30)
        blob_service = BlobServiceClient.from_connection_string(connection, api_version="2023-11-03")
        for container in blob_service.list_containers(name_starts_with=unique):
            client = blob_service.get_container_client(container["name"])
            if client.get_container_properties().lease.status == "locked":
                BlobLeaseClient(client).break_lease(lease_break_period=0)
            client.delete_container()
        table_service = TableServiceClient.from_connection_string(connection)
        for table in table_service.list_tables():
            if table.name.lower().startswith(unique):
                table_service.delete_table(table.name)
        queue_service = QueueServiceClient.from_connection_string(connection, api_version="2023-11-03")
        for queue in queue_service.list_queues(name_starts_with=unique):
            queue_service.delete_queue(queue["name"])
