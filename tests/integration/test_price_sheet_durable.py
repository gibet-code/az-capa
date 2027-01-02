from __future__ import annotations

import time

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
from functions.price_sheet_projection_bp import bp as projection_bp
from functions.vm_meters_bp import bp as meters_bp
from services import price_sheet
from services.data_collection.dispatcher import DataCollectionDispatcher
from services.price_sheet_reader import PriceSheetReader
from services import vm_meters
from services.vm_meter_reader import VmMeterReader
from services.vm_price_reader import VmPriceReader
from storage.billing_sources_store import BillingSourcesStore

ROW = b'123,m1,"D4s ""v5"", EU West",100 Hours,%s 00:00:00,16.3,,Consumption,Virtual Machines,MS-AZR-0017P,EUR,0\n' % price_sheet._now().strftime("%m/01/%Y").encode()
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
    for index in range(3):
        archive.writestr(f"sheet_{index}.csv", b"EnrollmentNumber,MeterId,Product,UnitOfMeasure,EffectiveStartDate,UnitPrice,Term,PriceType,MeterCategory,OfferId,CurrencyCode,IncludedQuantity\n" + ROW * 5000)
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

vm_meters.pipeline._regions = lambda: {"status": "ok", "regions": [f"region{index:02d}" for index in range(12)]}
WAITED = []
def fetch_vm_meters_page(region, url=None):
    if region == "region01" and not WAITED:
        WAITED.append(region)
        return {"status": "throttled", "retryAfter": 1}
    item = {"armSkuName": "Standard_D4s_v5", "meterId": "M1", "type": "Consumption", "serviceName": "Virtual Machines",
            "armRegionName": region, "productName": "Dsv5 Series", "meterName": "D4s v5", "unitOfMeasure": "1 Hour",
            "tierMinimumUnits": 0, "savingsPlan": [{"term": "3 Years"}]}
    return {"status": "ok", "items": [item], "nextUrl": None if url else "page2"}
vm_meters.client.fetch_vm_meters_page = fetch_vm_meters_page

app = df.DFApp(http_auth_level=func.AuthLevel.ANONYMOUS)
for blueprint in (bp, projection_bp, meters_bp):
    app.register_functions(blueprint)
dispatcher = DataCollectionDispatcher()

@app.route(route="test/start/{pipeline}/{action}/{trigger}", methods=["POST"])
@app.durable_client_input(client_name="client")
async def start(req: func.HttpRequest, client):
    result = await dispatcher.start(DurableClientAdapter(client), req.route_params["pipeline"], req.route_params["action"],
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
        "prices": {source: price.payg for (source, _), price in VmPriceReader().read({"good"}, {"m1"}).prices.items()},
        "meters": len(VmMeterReader().read({("standard_d4s_v5", f"region{index:02d}") for index in range(12)}).meters),
        "requests": REQUESTS, "history": [run["status"] for run in history["runs"]],
        "projections": [(run["trigger"], run["status"]) for run in
                        (await dispatcher.run_history(DurableClientAdapter(client), "price_sheet_projection"))["runs"]],
    }), mimetype="application/json")

'''

# Each pipeline alone: the end of a run starts nothing.
_ALONE = _APP + r'''
@app.activity_trigger(input_name="payload")
def record_run_outcome(payload: dict):
    dispatcher.record_outcome(payload["pipeline"], payload["instanceId"], payload["outcome"], payload.get("summary"))
'''

_CHAINED = _APP + r'''
from functions.data_collection_bp import bp as data_collection_bp
app.register_functions(data_collection_bp)
'''


def test_real_durable_collection_monthly_check_and_flush(tmp_path):
    with functions_host(tmp_path, _ALONE) as (base, run):
        result, _ = run("/test/start/price_sheet/refresh/manual", {})
        outcomes = {item["sourceId"]: item for item in result["output"]["outcomes"]}
        assert result["output"]["status"] == "partial", result
        assert outcomes["good"]["message"] == "15,000 rows"
        assert "HTTP 403" in outcomes["denied"]["message"]
        data = http_json(base + "/test/data")
        assert data["sheets"] == {"good": 15_000}
        # One pointer, one manifest and one file per CSV: no archive, link or checkpoint is left.
        assert len(data["blobs"]) == 5
        requests = len(data["requests"])
        again, _ = run("/test/start/price_sheet/refresh/scheduled", {})
        assert [item["sourceId"] for item in again["output"]["outcomes"]] == ["denied"]
        assert http_json(base + "/test/data")["requests"][requests:] == ["denied"]
        assert http_json(base + "/test/data")["sheets"] == {"good": 15_000}
        projected, _ = run("/test/start/price_sheet_projection/refresh/scheduled", {})
        assert projected["output"]["outcomes"][0]["message"] == "1 VM meters", projected
        assert run("/test/start/price_sheet_projection/refresh/scheduled", {})[0]["output"]["status"] == "no_work"
        meters, _ = run("/test/start/vm_meters/refresh/scheduled", {})
        assert meters["output"]["outcomes"][0]["message"] == "12 of 12 regions, 12 VM sizes", meters
        data = http_json(base + "/test/data")
        assert round(data["prices"]["good"], 6) == 0.163 and data["meters"] == 12
        flushed, _ = run("/test/start/price_sheet/flush/manual", {"targets": ["good"]})
        assert flushed["output"]["status"] == "completed", flushed
        data = http_json(base + "/test/data")
        assert data["sheets"] == {} and data["prices"], "projected prices stay after a flush of the sheets"
        assert [name for name in data["blobs"] if name.startswith("price-sheet/")] == ["price-sheet/current.json"]
        assert data["history"] == ["completed", "failed", "partial"]


def test_the_projection_starts_when_a_run_of_the_price_sheets_ends(tmp_path):
    with functions_host(tmp_path, _CHAINED) as (base, run):
        def projections(count):
            deadline = time.monotonic() + 60
            while True:
                data = http_json(base + "/test/data")
                if len(data["projections"]) >= count and "running" not in dict(map(reversed, data["projections"])):
                    return data
                assert time.monotonic() < deadline, data
                time.sleep(.5)

        result, _ = run("/test/start/price_sheet/refresh/manual", {})
        assert result["output"]["status"] == "partial", result
        data = projections(1)
        assert data["projections"] == [["dependency", "completed"]]
        assert round(data["prices"]["good"], 6) == 0.163
        run("/test/start/price_sheet/flush/manual", {})
        data = projections(2)
        assert data["projections"] == [["dependency", "no_work"], ["dependency", "completed"]]
        assert data["sheets"] == {} and data["prices"]
