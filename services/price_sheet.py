"""Price sheet acquisition: the latest full sheet of each billing source, as Parquet."""
from __future__ import annotations

import re
import stat
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from io import BufferedReader
from pathlib import PurePosixPath
from tempfile import TemporaryFile

import pyarrow as pa
import pyarrow.compute as pc

from clients import price_sheet as client
from core.identity import for_backend_operation
from services import billing_csv
from services.billing_transfer import copy_ranges
from storage.billing_sources_store import BillingSourcesStore
from storage.price_sheet_store import PREFIX, SCHEMA_VERSION, PriceSheetStore

PIPELINE_ID = "price_sheet"
_NUMBERS = {"unitprice", "baseprice", "marketprice", "includedquantity", "tierminimumunits"}
_DATES = {"effectivestartdate", "effectiveenddate"}
_MARKERS = {"EnterpriseAgreement": "enrollmentnumber", "MicrosoftCustomerAgreement": "billingaccountid"}
# Azure splits a sheet in files of about 70 MB. One file is converted per step.
_MAX_FILES = 1000
_MAX_FILE_BYTES = 1024 * 1024 * 1024


def _assert_operation_owner(run_id: str) -> None:
    from services.data_collection.dispatcher import DataCollectionDispatcher

    DataCollectionDispatcher().assert_operation_owner(PIPELINE_ID, run_id)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _column_type(name: str) -> pa.DataType:
    name = name.lower()
    return pa.float64() if name in _NUMBERS else pa.timestamp("ms") if name in _DATES else pa.string()


def _months(table: pa.Table) -> set[str]:
    """Months in which the pay-as-you-go prices start. Reservations can carry the download day."""
    columns = {name.lower(): name for name in table.schema.names}
    try:
        kind, start = table[columns["pricetype"]], table[columns["effectivestartdate"]]
    except KeyError as exc:
        raise ValueError("The price sheet doesn't have its price type or start date.") from exc
    starts = pc.unique(start.filter(pc.equal(pc.utf8_lower(kind), "consumption")).drop_null())
    return {f"{value:%Y-%m}" for value in starts.to_pylist()}


def archive_files(archive: zipfile.ZipFile) -> list[str]:
    """Names of the CSV files of a price sheet, refusing anything unexpected."""
    names: list[str] = []
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if (len(path.parts) != 1 or path.is_absolute() or re.search(r'[<>:"|?*\\]', info.filename)
                or path.suffix.lower() != ".csv" or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1):
            raise ValueError("The price sheet ZIP contains an unexpected file.")
        if not 0 < info.file_size <= _MAX_FILE_BYTES:
            raise ValueError("A price sheet file is empty or too large.")
        names.append(info.filename)
    if not names or len(names) > _MAX_FILES or len({name.casefold() for name in names}) != len(names):
        raise ValueError("The price sheet ZIP has missing, duplicate or excessive files.")
    return names


class PriceSheetPipeline:
    def __init__(self, store: PriceSheetStore, *, sources: BillingSourcesStore | None = None,
                 check_owner: Callable[[str], None] = _assert_operation_owner) -> None:
        self.store = store
        self._sources = sources or BillingSourcesStore()
        self._check_owner = check_owner

    # ── Collection ──────────────────────────────────────────────────────────
    def resolve_plan(self, request: dict) -> dict:
        """Sources to collect: those without the sheet of this month, or all when asked by a user."""
        self._check_owner(request["runId"])
        month = f"{_now():%Y-%m}"
        sheets = self.store.read_current()[0]["sheets"]
        units = []
        for source in self._sources.get()["sources"]:
            held = sheets.get(source["sourceId"], {}).get("month")
            if request.get("trigger") == "scheduled" and held == month:
                continue
            units.append({
                "runId": request["runId"], "source": source, "month": month,
                # A scheduled run skips an EA period that is already held, until the next one opens.
                "skipMonth": held if request.get("trigger") == "scheduled" else None,
                "prefix": f"{PREFIX}runs/{request['runId']}/{source['sourceId']}/",
            })
        return {"units": units}

    def report(self, request: dict) -> dict:
        unit = request["unit"]
        self._check_owner(unit["runId"])
        name = unit["prefix"] + "private/report.json"
        receipt = self.store.get_json(name) or {}
        if receipt.get("status") != "ok":
            token = for_backend_operation().get_token()
            if "month" not in receipt:
                receipt["month"] = unit["month"]
                if unit["source"]["agreementType"] == "EnterpriseAgreement":
                    latest = client.latest_ea_month(unit["source"]["scope"], token)
                    if latest["status"] != "ok":
                        return latest
                    receipt["month"] = latest["month"]
                if receipt["month"] == unit["skipMonth"]:
                    return {"status": "unchanged", "month": receipt["month"]}
            result = client.request_report(unit["source"], receipt["month"], token, receipt.get("pollUrl"))
            if result["status"] not in {"ok", "pending"}:
                return result
            receipt.update(result)
            self.store.put_json(name, receipt)
        # The signed URL stays in private storage.
        return {key: receipt[key] for key in ("status", "month", "bytes", "retryAfter")
                if key in receipt and (key != "retryAfter" or receipt["status"] == "pending")}

    def transfer(self, request: dict) -> dict:
        unit = request["unit"]
        self._check_owner(unit["runId"])
        receipt = self.store.get_json(unit["prefix"] + "private/report.json")
        return copy_ranges(
            self.store, receipt["url"], unit["prefix"] + "raw/sheet.zip", total=receipt["bytes"],
            offset=request["offset"], etag=request.get("etag") or receipt["etag"],
            check_owner=lambda: self._check_owner(unit["runId"]),
        )

    def _archive(self, unit: dict) -> zipfile.ZipFile:
        blob = self.store.open_blob(unit["prefix"] + "raw/sheet.zip")
        return zipfile.ZipFile(BufferedReader(blob, billing_csv.BLOCK_BYTES))

    def inspect(self, request: dict) -> dict:
        self._check_owner(request["unit"]["runId"])
        with self._archive(request["unit"]) as archive:
            return {"fileBytes": [archive.getinfo(name).file_size for name in archive_files(archive)]}

    def convert(self, request: dict) -> dict:
        """Convert one file of the archive. A repeated attempt returns the saved result."""
        unit, index = request["unit"], request["file"]
        self._check_owner(unit["runId"])
        checkpoint = unit["prefix"] + f"files/{index:05d}.json"
        saved = self.store.get_json(checkpoint)
        if saved is not None:
            return {"rows": saved["rows"]}
        with self._archive(unit) as archive, TemporaryFile() as stream:
            info = archive.getinfo(archive_files(archive)[index])
            columns, months = None, set()
            with archive.open(info) as source, billing_csv.ParquetFileWriter(stream) as writer:
                for block in billing_csv.record_blocks(iter(lambda: source.read(billing_csv.BLOCK_BYTES), b"")):
                    if columns is None:
                        columns, header = billing_csv.split_header(block)
                        if _MARKERS[unit["source"]["agreementType"]] not in {name.lower() for name in columns}:
                            raise ValueError("The price sheet doesn't have the columns of its agreement type.")
                        block = block[header:]
                    table = billing_csv.parse_block(block, columns, _column_type)
                    if table.num_rows:
                        writer.write(table)
                        months |= _months(table)
            result = {"index": index, "rows": writer.rows, "blob": None, "bytes": 0, "months": sorted(months)}
            if writer.rows:
                self._check_owner(unit["runId"])
                result["blob"] = unit["prefix"] + f"parquet/{index:05d}.parquet"
                result["bytes"] = self.store.put_parquet_file(result["blob"], stream)
        self.store.put_json(checkpoint, result)
        return {"rows": writer.rows}

    def publish(self, request: dict) -> dict:
        """Replace the sheet of one source, once all its files are converted."""
        unit = request["unit"]
        self._check_owner(unit["runId"])
        files, cursor = [], None
        while True:
            page = self.store.json_page(unit["prefix"] + "files/", cursor)
            files += page["records"]
            cursor = page["cursor"]
            if not cursor:
                break
        files.sort(key=lambda item: item["index"])
        if [item["index"] for item in files] != list(range(request["files"])):
            raise ValueError("The price sheet is missing converted files.")
        rows = sum(item["rows"] for item in files)
        if not rows:
            raise ValueError("The price sheet is empty.")
        # Azure doesn't say which month it returned, and can still return the previous one.
        months = {month for item in files for month in item["months"]}
        if len(months) != 1:
            raise ValueError("The month of the price sheet is missing or ambiguous.")
        [month] = months
        source = unit["source"]
        self.store.put_json(unit["prefix"] + "manifest.json", {"files": [item for item in files if item["rows"]]})
        state, etag = self.store.read_current()
        if month < state["sheets"].get(source["sourceId"], {}).get("month", ""):
            return {"status": "error", "error": f"Azure returned an older price sheet, of {month}."}
        state["sheets"][source["sourceId"]] = {
            "source": source, "month": month, "collectedAt": _now().isoformat(), "prefix": unit["prefix"],
            "rows": rows, "bytes": sum(item["bytes"] for item in files),
        }
        self._check_owner(unit["runId"])
        self.store.commit_current(state, etag)
        return {"rows": rows, "month": month}

    def sweep(self, request: dict) -> dict:
        self._check_owner(request["runId"])
        cursor = self.store.sweep(request.get("cursor"))
        return {"done": cursor is None, "cursor": cursor}

    # ── Flush and description ───────────────────────────────────────────────
    def flush(self, request: dict) -> dict:
        """Unpublish everything, or only ``targets`` (source IDs), then delete the files."""
        self._check_owner(request["runId"])
        if not {"runId", "cursor", "targets"}.issuperset(request):
            raise ValueError("Unknown price sheet flush selection.")
        if request.get("cursor") is None:
            targets = request.get("targets")
            state, etag = self.store.read_current()
            state["sheets"] = {} if targets is None else {
                source_id: sheet for source_id, sheet in state["sheets"].items() if source_id not in targets
            }
            self.store.commit_current(state, etag)
        return self.sweep({"runId": request["runId"], "cursor": request.get("cursor")})

    def flush_targets(self) -> list[dict]:
        return sorted(({
            "id": source_id, "label": sheet["source"]["displayName"], "description": sheet["source"]["displayId"],
            "bytes": sheet["bytes"],
        } for source_id, sheet in self.store.read_current()[0]["sheets"].items()),
            key=lambda target: (target["label"].lower(), target["id"]))

    def source_data(self) -> dict[str, dict]:
        """Billing sources with a price sheet, and its month, size and date."""
        return {source_id: {
            "source": sheet["source"], "month": sheet["month"], "lastUpdated": sheet["collectedAt"], "bytes": sheet["bytes"],
        } for source_id, sheet in self.store.read_current()[0]["sheets"].items()}

    def status(self, _request: dict) -> dict:
        sheets = self.store.read_current()[0]["sheets"]
        return {
            "hasData": bool(sheets), "isRefreshEnabled": True,
            "lastUpdated": max((sheet["collectedAt"] for sheet in sheets.values()), default=None),
            "sheets": [{"id": source_id, "name": sheet["source"]["displayName"], "month": sheet["month"], "rows": sheet["rows"]}
                       for source_id, sheet in sheets.items()],
            "rowCount": sum(sheet["rows"] for sheet in sheets.values()),
        }


pipeline = PriceSheetPipeline(PriceSheetStore())
