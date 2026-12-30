"""Hourly VM prices of each price sheet: pay-as-you-go, reservations and savings plans."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from functools import partial
from io import BytesIO

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from core.units_of_measure import get_quantity
from services.price_sheet_reader import PriceSheetReader
from storage.vm_price_store import PREFIX, VmPriceStore

PIPELINE_ID = "price_sheet_projection"
# Change it with the rules below: every sheet is then projected again.
RULES_VERSION = 1
MODELS = ("payg", "ri1y", "ri3y", "sp1y", "sp3y")
SCHEMA = pa.schema([("MeterId", pa.string()), ("Currency", pa.string()), *((model, pa.float64()) for model in MODELS)])
_KINDS = {
    "consumption|": "payg", "reservedinstance|p1y": "ri1y", "reservedinstance|p3y": "ri3y",
    "savingsplan|p1y": "sp1y", "savingsplan|p3y": "sp3y",
}
# A reservation price is for its whole term, although its unit says 1 Hour.
_TERM_HOURS = {"ri1y": 8760.0, "ri3y": 26280.0}
_COLUMNS = ("MeterCategory", "MeterId", "PriceType", "Term", "UnitOfMeasure", "UnitPrice", "EffectiveStartDate")
# Offer, currency and quantity columns, then the offer of regular subscriptions: Dev/Test rows are ignored.
_AGREEMENTS = {
    "EnterpriseAgreement": (("OfferId", "CurrencyCode", "IncludedQuantity"), "ms-azr-0017p"),
    "MicrosoftCustomerAgreement": (("ProductOrderName", "Currency", "TierMinimumUnits"), "azure plan"),
}
_NAMES = [*_COLUMNS, "Offer", "Currency", "Quantity"]


def _columns(names: Iterable[str], agreement_type: str) -> list[str]:
    """Names in the sheet of the columns needed, whatever their case."""
    found = {name.lower(): name for name in names}
    wanted = [*_COLUMNS, *_AGREEMENTS[agreement_type][0]]
    missing = [name for name in wanted if name.lower() not in found]
    if missing:
        raise ValueError(f"The price sheet doesn't have these columns: {', '.join(missing)}.")
    return [found[name.lower()] for name in wanted]


def _text(values):
    return pc.utf8_lower(pc.utf8_trim_whitespace(pc.fill_null(values, "")))


def _mapped(values: pa.ChunkedArray, convert: Callable[[str], object], result: pa.DataType) -> pa.Array:
    """Convert a column that has few distinct values."""
    encoded = values.combine_chunks().dictionary_encode()
    return pa.array([convert(value) for value in encoded.dictionary.to_pylist()], result).take(encoded.indices)


def _unit_hours(value: str) -> float | None:
    try:
        return float(get_quantity(value, 1, "1 Hour")) or None
    except ValueError:
        return None


def project(batches: Iterable[pa.RecordBatch], agreement_type: str) -> pa.Table:
    """Prices per meter. A model without exactly one usable price has none."""
    kept = []
    for batch in batches:
        batch = batch.filter(pc.equal(_text(batch.column(0)), "virtual machines"))
        if batch.num_rows:
            kept.append(batch)
    if not kept:
        return SCHEMA.empty_table()
    rows = pa.Table.from_batches(kept).rename_columns(_NAMES)
    kinds = pc.binary_join_element_wise(_text(rows["PriceType"]), _text(rows["Term"]), "|")
    rows = rows.append_column("Model", _mapped(kinds, _KINDS.get, pa.string()))
    regular = pc.or_(pc.equal(_text(rows["Offer"]), _AGREEMENTS[agreement_type][1]),
                     pc.is_in(rows["Model"], pa.array(list(_TERM_HOURS))))
    rows = rows.filter(pc.and_(pc.is_valid(rows["Model"]), regular))
    if not rows.num_rows:
        return SCHEMA.empty_table()
    hours = pc.coalesce(_mapped(rows["Model"], _TERM_HOURS.get, pa.float64()),
                        _mapped(_text(rows["UnitOfMeasure"]), _unit_hours, pa.float64()))
    price = pc.divide(rows["UnitPrice"], hours)
    usable = pc.and_(pc.greater(price, 0), pc.equal(pc.fill_null(rows["Quantity"], 0), 0))
    rows = pa.table({
        "MeterId": _text(rows["MeterId"]), "Model": rows["Model"], "Currency": pc.utf8_upper(_text(rows["Currency"])),
        "Start": rows["EffectiveStartDate"],
        "Price": pc.if_else(pc.fill_null(usable, False), price, pa.scalar(None, pa.float64())),
    })
    # A price that changes during the month keeps its first value.
    first = rows.group_by(["MeterId", "Model"]).aggregate([("Start", "min")])
    rows = rows.join(first, ["MeterId", "Model"])
    rows = rows.filter(pc.equal(rows["Start"], rows["Start_min"]))
    groups = rows.group_by(["MeterId", "Model"]).aggregate([
        ("Price", "min"), ("Price", "max"), ("Currency", "min"), ("Currency", "max"),
        ("Price", "count", pc.CountOptions(mode="only_null")),
    ])
    meters: dict[str, dict] = {}
    mixed = {""}
    for row in groups.to_pylist():
        meter = meters.setdefault(row["MeterId"], {"MeterId": row["MeterId"], "Currency": row["Currency_min"]})
        if not meter["Currency"] or {row["Currency_min"], row["Currency_max"]} != {meter["Currency"]}:
            mixed.add(row["MeterId"])
        low, high = row["Price_min"], row["Price_max"]
        # The same price can be given for 10 and for 100 hours.
        if not row["Price_count"] and high - low <= high * 1e-9:
            meter[row["Model"]] = low
    return pa.Table.from_pylist([
        meter for key, meter in sorted(meters.items())
        if key not in mixed and any(model in meter for model in MODELS)
    ], SCHEMA)


class PriceSheetProjectionPipeline:
    def __init__(self, store: VmPriceStore, sheets: PriceSheetReader, *,
                 check_owner: Callable[[str], None] | None = None) -> None:
        if check_owner is None:
            from services.data_collection.dispatcher import DataCollectionDispatcher

            check_owner = partial(DataCollectionDispatcher().assert_operation_owner, PIPELINE_ID)
        self.store = store
        self._sheets = sheets
        self._check_owner = check_owner

    def resolve_plan(self, request: dict) -> dict:
        """Sources whose sheet, or the rules, changed since their last projection."""
        self._check_owner(request["runId"])
        entries = self.store.entries()
        return {"units": [
            {"runId": request["runId"], "sourceId": sheet.source_id, "name": sheet.source_name, "month": sheet.month}
            for sheet in self._sheets.sheets()
            if (entry := entries.get(sheet.source_id)) is None
            or (entry["generation"], entry["rulesVersion"]) != (sheet.generation, RULES_VERSION)
        ]}

    def build(self, unit: dict) -> dict:
        self._check_owner(unit["runId"])
        sheet = next(sheet for sheet in self._sheets.sheets() if sheet.source_id == unit["sourceId"])
        columns = _columns(self._sheets.columns(sheet), sheet.agreement_type)
        prices = project(self._sheets.batches(sheet, columns), sheet.agreement_type)
        if not prices.num_rows:
            raise ValueError("The price sheet has no usable VM price.")
        stream = BytesIO()
        pq.write_table(prices, stream, compression="zstd")
        blob = f"{PREFIX}{sheet.source_id}/{unit['runId']}.parquet"
        self._check_owner(unit["runId"])
        size = self.store.put_parquet_file(blob, stream)
        self.store.commit_entry(sheet.source_id, {
            "name": sheet.source_name, "month": sheet.month, "collectedAt": sheet.collected_at.isoformat(),
            "projectedAt": datetime.now(timezone.utc).isoformat(), "generation": sheet.generation,
            "rulesVersion": RULES_VERSION, "meters": prices.num_rows, "blob": blob, "bytes": size,
        })
        return {"month": sheet.month, "meters": prices.num_rows}

    def cleanup(self, request: dict) -> dict:
        self._check_owner(request["runId"])
        self.store.delete_unused(PREFIX, {entry["blob"] for entry in self.store.entries().values()})
        return {}

    def flush(self, request: dict) -> dict:
        self._check_owner(request["runId"])
        self.store.clear()
        return self.cleanup(request)

    def status(self, _request: dict) -> dict:
        entries = self.store.entries()
        return {
            "hasData": bool(entries), "isRefreshEnabled": True,
            "lastUpdated": max((entry["projectedAt"] for entry in entries.values()), default=None),
            "sources": [{"id": source_id, "name": entry["name"], "month": entry["month"], "meters": entry["meters"]}
                        for source_id, entry in sorted(entries.items(), key=lambda item: item[1]["name"].lower())],
        }


pipeline = PriceSheetProjectionPipeline(VmPriceStore(), PriceSheetReader())
