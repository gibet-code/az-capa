from __future__ import annotations

from tests.integration._functions_host import functions_host, http_json


_APP = r'''
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import azure.functions as func
import azure.durable_functions as df
from clients import billing_reports
from functions._durable import DurableClientAdapter
from functions.price_sheet_bp import bp
from services import price_sheet
from services.data_collection.dispatcher import DataCollectionDispatcher
from services.price_sheet_reader import PriceSheetReader
from storage.billing_sources_store import BillingSourcesStore

ROW = b'123,m1,"D4s ""v5"", EU West",100 Hours,%s 00:00:00,16.3,,Consumption\n' % price_sheet._now().strftime("%m/01/%Y").encode()
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
    for index in range(3):
        archive.writestr(f"sheet_{index}.csv", b"EnrollmentNumber,MeterId,Product,UnitOfMeasure,EffectiveStartDate,UnitPrice,Term,PriceType\n" + ROW * 5000)
RAW = buffer.getvalue()
billing_reports.TRANSFER_BYTES = 256

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        start, end = map(int, self.headers["Range"][6:].split("-"))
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
SOURCES = [{"sourceId": key, "scope": "/providers/Microsoft.Billing/billingAccounts/" + key, "displayId": key,
            "agreementType": "EnterpriseAgreement", "displayName": key} for key in ("good", "denied")]
BillingSourcesStore.get = lambda self: {"revision": 0, "sources": SOURCES}
price_sheet.for_backend_operation = lambda: SimpleNamespace(get_token=lambda: "synthetic")
REQUESTS = []
def request_report(source, month, token, poll_url=None):
    REQUESTS.append(source["sourceId"])
    if source["sourceId"] == "denied":
        return {"status": "error", "error": "Synthetic HTTP 403."}
    if poll_url is None:
        return {"status": "pending", "pollUrl": "https://management.azure.com/poll", "retryAfter": 1}
    url = f"http://127.0.0.1:{server.server_port}/sheet.zip"
    size = billing_reports.download_size(url, "Synthetic")
    return {**size, "url": url}
price_sheet.client.request_report = request_report
price_sheet.client.latest_ea_month = lambda scope, token: {"status": "ok", "month": price_sheet._now().strftime("%Y-%m")}

app = df.DFApp(http_auth_level=func.AuthLevel.ANONYMOUS)
app.register_functions(bp)
dispatcher = DataCollectionDispatcher()

@app.route(route="test/start/{action}/{trigger}", methods=["POST"])
@app.durable_client_input(client_name="client")
async def start(req: func.HttpRequest, client):
    result = await dispatcher.start(DurableClientAdapter(client), "price_sheet", req.route_params["action"],
                                    req.route_params["trigger"], operation_input=req.get_json())
    return func.HttpResponse(json.dumps({"status": result.status, "instanceId": result.instance_id}), mimetype="application/json")

@app.route(route="test/status/{instance}", methods=["GET"])
@app.durable_client_input(client_name="client")
async def status(req: func.HttpRequest, client):
    return func.HttpResponse(json.dumps((await client.get_status(req.route_params["instance"])).to_json()), mimetype="application/json")

@app.route(route="test/data", methods=["GET"])
@app.durable_client_input(client_name="client")
async def data(req: func.HttpRequest, client):
    reader = PriceSheetReader()
    history = await dispatcher.run_history(DurableClientAdapter(client), "price_sheet")
    return func.HttpResponse(json.dumps({
        "sheets": {sheet.source_id: sum(batch.num_rows for batch in reader.batches(sheet, ["UnitPrice"])) for sheet in reader.sheets()},
        "blobs": [blob.name for blob in price_sheet.pipeline.store.container().list_blobs()],
        "requests": REQUESTS, "history": [run["status"] for run in history["runs"]],
    }), mimetype="application/json")

@app.activity_trigger(input_name="payload")
def record_run_outcome(payload: dict):
    dispatcher.record_outcome(payload["pipeline"], payload["instanceId"], payload["outcome"], payload.get("summary"))
'''


def test_real_durable_collection_monthly_check_and_flush(tmp_path):
    with functions_host(tmp_path, _APP) as (base, run):
        result, _ = run("/test/start/refresh/manual", {})
        outcomes = {item["sourceId"]: item for item in result["output"]["outcomes"]}
        assert result["output"]["status"] == "partial", result
        assert outcomes["good"]["message"] == "15,000 rows"
        assert "HTTP 403" in outcomes["denied"]["message"]
        data = http_json(base + "/test/data")
        assert data["sheets"] == {"good": 15_000}
        # One pointer, one manifest and one file per CSV: no archive, link or checkpoint is left.
        assert len(data["blobs"]) == 5
        requests = len(data["requests"])
        again, _ = run("/test/start/refresh/scheduled", {})
        assert [item["sourceId"] for item in again["output"]["outcomes"]] == ["denied"]
        assert http_json(base + "/test/data")["requests"][requests:] == ["denied"]
        assert http_json(base + "/test/data")["sheets"] == {"good": 15_000}
        flushed, _ = run("/test/start/flush/manual", {"targets": ["good"]})
        assert flushed["output"]["status"] == "completed", flushed
        data = http_json(base + "/test/data")
        assert data["sheets"] == {} and len(data["blobs"]) == 1
        assert data["history"] == ["completed", "failed", "partial"]
