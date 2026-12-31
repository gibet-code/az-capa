"""Opt-in real Functions/Durable flow with synthetic billing and isolated local stores."""
from __future__ import annotations

from tests.integration._functions_host import functions_host, http_json


_APP = r'''
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
import azure.functions as func
import azure.durable_functions as df
from clients import billing_reports
from services import billing_transfer, cost_details
from services.cost_details_projection_loader import CostDetailsProjectionLoader
from storage.billing_sources_store import BillingSourcesStore
from functions.cost_details_bp import bp
from functions.cost_details_projection_bp import bp as projection_bp
from functions._durable import DurableClientAdapter
from services.data_collection.dispatcher import DataCollectionDispatcher

RAW = (b"Date,SubscriptionId,ResourceId,Quantity,UnitOfMeasure,CostInBillingCurrency,BillingCurrency,"
       b"PricingModel,ChargeType,MeterCategory,FutureField\n"
       b"2026-11-01,outside,/SUBSCRIPTIONS/outside/VM,1,1 Hour,-0.01,USD,Spot,Usage,Virtual Machines,preserved\n"
       b"2026-11-01,,,0,,0,USD,OnDemand,Refund,Financial,financial\n"
       b"2026-11-01,outside,/SUBSCRIPTIONS/outside/VM,1,1 Hour,-0.01,USD,Spot,Usage,Virtual Machines,preserved\n")
billing_reports.TRANSFER_BYTES = 16
first_ranges = threading.Barrier(billing_transfer.DOWNLOAD_CONCURRENCY)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        start, end = map(int, self.headers["Range"][6:].split("-"))
        if start < billing_transfer.DOWNLOAD_CONCURRENCY * billing_reports.TRANSFER_BYTES:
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
BillingSourcesStore.get = lambda self: {"revision": 0, "sources": SOURCES}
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


def test_real_durable_partial_publication_progress_and_targeted_flush(tmp_path):
    with functions_host(tmp_path, _APP) as (base, run_route):
        def run(action, operation, *, projection=False):
            return run_route(("/test/projection/start/" if projection else "/test/start/") + action, operation)

        result, progress = run("refresh", {})
        assert result["output"]["status"] == "partial", result
        assert sum(item["status"] == "completed" for item in result["output"]["outcomes"]) == 6
        assert sum(item["status"] == "failed" for item in result["output"]["outcomes"]) == 3
        detail = http_json(base + "/test/data")
        assert detail["rowCount"] == 9
        assert all(item["sourceId"] in {"synthetic", "empty"} for item in detail["snapshots"])
        empty = [item for item in detail["snapshots"] if item["sourceId"] == "empty"]
        assert len(empty) == 3
        assert all(item["rows"] == item["sourceRows"] == item["shardCount"] == 0 for item in empty)
        assert result["customStatus"]["complete"] < 1
        projected, _ = run("refresh", {}, projection=True)
        assert projected["output"]["status"] == "completed", projected
        projection_data = http_json(base + "/test/projection/data")
        assert projection_data["loadedRows"] == 6
        assert projection_data["snapshotCount"] == 6
        assert set(projection_data["enabledSourceIds"]) == {"synthetic", "empty", "denied"}
        assert projection_data["rowSources"] == ["synthetic"]
        unchanged, _ = run("refresh", {}, projection=True)
        assert unchanged["output"]["status"] == "no_work"
        assert http_json(base + "/test/projection/history")["runs"][0]["status"] == "no_work"
        assert http_json(base + "/test/projection/history")["runs"][0]["progress"]["complete"] is None
        builder_flush, _ = run("flush", {}, projection=True)
        assert builder_flush["output"]["status"] == "completed"
        assert not http_json(base + "/test/projection/data")["hasData"]
        assert http_json(base + "/test/data")["rowCount"] == 9
        run("refresh", {}, projection=True)
        flushed, _ = run("flush", {"targets": ["synthetic"]})
        assert flushed["output"]["status"] == "completed", flushed
        assert http_json(base + "/test/data")["snapshotCount"] == 3
        assert http_json(base + "/test/projection/data")["loadedRows"] == 6
        run("refresh", {}, projection=True)
        assert http_json(base + "/test/projection/data")["loadedRows"] == 0
        assert http_json(base + "/test/projection/data")["snapshotCount"] == 3
        full, _ = run("flush", {})
        assert full["output"]["status"] == "completed", full
        assert http_json(base + "/test/data")["snapshotCount"] == 0
        assert http_json(base + "/test/data")["billingCalls"] == detail["billingCalls"] == 9
