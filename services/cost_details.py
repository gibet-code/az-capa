"""Preview acquisition and bounded conversion; existing usage projections are untouched."""
from __future__ import annotations

import csv
import io
import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import pyarrow as pa
import pyarrow.parquet as pq

from clients import cost_details as client
from core import settings
from core.identity import for_backend_operation
from storage.cost_details_store import CURRENT, PREFIX, SCHEMA_VERSION, CostDetailsStore

_BATCH_BYTES = 32 * 1024 * 1024
_DOWNLOAD_CONCURRENCY = 8
_MAX_RECORD_BYTES = 8 * 1024 * 1024
_MAX_ROWS = 50_000
_NUMBERS = {
    "quantity", "cost", "costinbillingcurrency", "costinpricingcurrency", "costinusd",
    "effectiveprice", "unitprice", "paygprice", "paygcostinbillingcurrency", "paygcostinusd",
    "exchangeratepricingtobilling",
}
csv.field_size_limit(_MAX_RECORD_BYTES)


def _assert_operation_owner(run_id: str | None) -> None:
    from services.data_collection.dispatcher import DataCollectionDispatcher

    if not isinstance(run_id, str) or not run_id:
        raise ValueError("Cost Details activity requires an operation identity.")
    DataCollectionDispatcher().assert_operation_owner("cost_details", run_id)


def _next_month(value: date) -> date:
    return (value.replace(day=28) + timedelta(days=4)).replace(day=1)


def retention_start(today: date, months: int) -> date:
    ordinal = today.year * 12 + today.month - 1 - months
    return date(ordinal // 12, ordinal % 12 + 1, 1)


def monthly_windows(today: date, finalization_day: int, snapshots: dict, retention_months: int = 2) -> list[dict]:
    current = today.replace(day=1)
    result = []
    start = retention_start(today, retention_months)
    while start <= current:
        following = _next_month(start)
        end = min(today, following - timedelta(days=1))
        closes_on = following.replace(day=finalization_day)
        existing = snapshots.get(start.strftime("%Y-%m"), {})
        if (
            existing.get("finalizedAt") and datetime.fromisoformat(existing["finalizedAt"]).date() >= closes_on
            and existing.get("start") == start.isoformat()
            and existing.get("end") == (following - timedelta(days=1)).isoformat()
        ):
            start = following
            continue
        result.append({
            "month": start.strftime("%Y-%m"), "start": start.isoformat(), "end": end.isoformat(),
            "finalizedAt": today.isoformat() if today >= closes_on and end == following - timedelta(days=1) else None,
        })
        start = following
    return result


def _billing_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        try:
            return datetime.strptime(value, "%m/%d/%Y").date()
        except ValueError as exc:
            raise ValueError("Cost Details has an invalid billing Date; expected ISO or MM/DD/YYYY.") from exc


class _CsvLines:
    def __init__(self, source, offset: int) -> None:
        self.source = iter(source)
        self.offset = offset
        self.record_start = offset

    def __iter__(self):
        return self

    def __next__(self) -> str:
        offset, raw = next(self.source)
        if offset - self.record_start > _MAX_RECORD_BYTES:
            raise ValueError("Cost Details CSV record exceeds the 8 MiB preview limit.")
        text = raw.decode("utf-8-sig" if self.offset == 0 else "utf-8")
        self.offset = offset
        return text


def convert_batch(store, raw_name: str, total: int, offset: int, columns: list[str] | None,
                  output_prefix: str) -> dict:
    """Checkpoint only after csv.reader finishes a complete logical record."""
    lines = _CsvLines(store.physical_lines(raw_name, offset, total), offset)
    reader = csv.reader(lines, strict=True)
    if offset == 0:
        columns = next(reader, [])
        if (
            not columns or len(columns) > 512 or any(not name.strip() for name in columns)
            or len({name.lower() for name in columns}) != len(columns)
        ):
            raise ValueError("Cost Details CSV has missing, duplicate or excessive columns.")
    if not columns:
        raise ValueError("Cost Details conversion checkpoint is missing column names.")
    lower = [name.lower() for name in columns]
    if "date" not in lower:
        raise ValueError("Cost Details CSV is missing Date.")
    date_index = lower.index("date")
    rows = []
    source_rows = 0
    while lines.offset < total and source_rows < _MAX_ROWS and lines.offset - offset < _BATCH_BYTES:
        lines.record_start = lines.offset
        row = next(reader, None)
        if row is None:
            break
        if not row:
            continue
        if len(row) != len(columns):
            raise ValueError("Cost Details CSV record does not match its header.")
        source_rows += 1
        rows.append(row)
    shards = []
    if rows:
        arrays = {}
        for index, name in enumerate(columns):
            values = [row[index] for row in rows]
            if index == date_index:
                arrays[name] = pa.array([_billing_date(value) for value in values], type=pa.date32())
            elif name.lower() in _NUMBERS:
                numbers = [float(value) if value else None for value in values]
                if any(value is not None and not math.isfinite(value) for value in numbers):
                    raise ValueError(f"Cost Details numeric column {name} has a non-finite value.")
                arrays[name] = pa.array(numbers, type=pa.float64())
            else:
                arrays[name] = pa.array(values, type=pa.string())
        table = pa.table(arrays)
        buffer = io.BytesIO()
        pq.write_table(table, buffer, compression="snappy", row_group_size=8192, write_statistics=True)
        data = buffer.getvalue()
        name = f"{output_prefix}/part-{offset:020d}.parquet"
        store.put_parquet(name, data)
        days = [_billing_date(row[date_index]).isoformat() for row in rows]
        shards.append({"blob": name, "start": min(days), "end": max(days),
                       "rows": len(rows), "bytes": len(data)})
    if lines.offset <= offset and offset < total:
        raise ValueError("Cost Details conversion made no progress.")
    return {"offset": lines.offset, "columns": columns, "sourceRows": source_rows,
            "shards": shards, "done": lines.offset == total}


class CostDetailsPipeline:
    def __init__(self, store: CostDetailsStore, *,
                 check_owner: Callable[[str | None], None] = _assert_operation_owner) -> None:
        self.store = store
        self._check_owner = check_owner

    def resolve_plan(self, _request: dict) -> dict:
        from storage.cost_details_config_store import CostDetailsConfigStore

        generation = _request["runId"]
        self._check_owner(generation)
        plan_name = f"{PREFIX}plans/{generation}.json"
        saved = self.store.get_json(plan_name)
        if saved is not None:
            return saved
        configuration = CostDetailsConfigStore().read()
        day = settings.cost_details_finalization_day()
        retention = settings.cost_details_retention_months()
        if configuration["sources"] and retention > client.MAX_HISTORY_MONTHS:
            raise ValueError(
                f"Requested Cost Details history exceeds the API's {client.MAX_HISTORY_MONTHS}-month history limit; "
                "unsupported months cannot be acquired. Reduce COST_DETAILS_RETENTION_MONTHS."
            )
        today = datetime.now(timezone.utc).date()
        state, etag = self.store.read_current()
        state = state or {"schemaVersion": SCHEMA_VERSION, "snapshots": {}, "retired": []}
        if state.get("schemaVersion") != SCHEMA_VERSION:
            raise ValueError("Discard prototype Cost Details data before collecting; no migration is supported.")
        cutoff = retention_start(today, retention).isoformat()
        for key, entry in list(state["snapshots"].items()):
            if entry["end"] < cutoff:
                state.setdefault("retired", []).append({"prefix": entry["prefix"]})
                del state["snapshots"][key]
        state["generation"] = generation
        self.store.commit_current(state, etag)
        units = []
        snapshots = state["snapshots"] if state else {}
        for source in configuration["sources"]:
            existing = {entry["month"]: entry for entry in snapshots.values()
                        if entry["sourceId"] == source["sourceId"]}
            for window in monthly_windows(today, day, existing, retention):
                key = f"{source['sourceId']}/{window['month']}"
                units.append({
                    **window, "key": key, "scope": source["scope"], "source": source,
                    "sourceId": source["sourceId"], "generation": generation,
                    "prefix": f"{PREFIX}runs/{generation}/{key}/", "metric": "AmortizedCost",
                })
        plan = {"action": "load", "generation": generation,
                "baseGeneration": state.get("generation"), "metric": "AmortizedCost", "workUnits": units}
        self.store.put_json(plan_name, plan)
        return plan

    def report(self, request: dict) -> dict:
        unit = request["unit"]
        self._check_owner(unit.get("generation"))
        name = unit["prefix"] + "private/report.json"
        receipt = self.store.get_json(name)
        if receipt and receipt["status"] == "ok":
            return {"status": "ok", "partCount": len(receipt["parts"]),
                    "partBytes": [part["bytes"] for part in receipt["parts"]]}
        result = client.request_report(
            unit["scope"], for_backend_operation().get_token(), unit["start"], unit["end"],
            unit["metric"], receipt.get("pollUrl") if receipt else None,
        )
        if result["status"] in {"ok", "pending"}:
            self.store.put_json(name, result)
        return {key: value for key, value in result.items() if key not in {"parts", "pollUrl"}} | (
            {"partCount": len(result["parts"]), "partBytes": [part["bytes"] for part in result["parts"]]}
            if result["status"] == "ok" else {}
        )

    def transfer(self, request: dict) -> dict:
        unit = request["unit"]
        self._check_owner(unit.get("generation"))
        receipt = self.store.get_json(unit["prefix"] + "private/report.json")
        part = receipt["parts"][request["part"]]
        offset = request["offset"]
        if offset < 0 or offset >= part["bytes"]:
            raise ValueError("Invalid Cost Details source range.")
        offsets = range(
            offset, min(part["bytes"], offset + _DOWNLOAD_CONCURRENCY * client.TRANSFER_BYTES),
            client.TRANSFER_BYTES,
        )
        with ThreadPoolExecutor(max_workers=_DOWNLOAD_CONCURRENCY) as executor:
            futures = [
                executor.submit(client.download_range, part["url"], start, part["bytes"], request.get("etag"))
                for start in offsets
            ]
            results = [future.result() for future in futures]
        failures = [result for result in results if result["status"] != "ok"]
        if failures:
            errors = [result for result in failures if result["status"] == "error"]
            return errors[0] if errors else max(failures, key=lambda result: result["retryAfter"])
        etag = results[0]["etag"]
        if any(result["etag"] != etag for result in results):
            raise ValueError("Cost Details source changed between parallel ranges.")
        # Stage in byte order so the final range cannot commit before its peers.
        for start, result in zip(offsets, results):
            self._check_owner(unit.get("generation"))
            self.store.stage_range(
                unit["prefix"] + f"raw/{request['part']}.csv", start, result["data"],
                part["bytes"], client.TRANSFER_BYTES,
            )
        end = offsets[-1] + len(results[-1]["data"])
        return {"status": "ok", "offset": end, "total": part["bytes"],
                "etag": etag, "done": end == part["bytes"]}

    def convert(self, request: dict) -> dict:
        unit, part, offset = request["unit"], request["part"], request["offset"]
        self._check_owner(unit.get("generation"))
        checkpoint = unit["prefix"] + f"chunks/{part}/{offset:020d}.json"
        saved = self.store.get_json(checkpoint)
        if saved is not None:
            return {key: saved[key] for key in ("offset", "columns", "done")}
        result = convert_batch(
            self.store, unit["prefix"] + f"raw/{part}.csv", request["total"], offset,
            request.get("columns"), unit["prefix"] + f"parquet/source={part}",
        )
        self.store.put_json(checkpoint, result)
        return {key: result[key] for key in ("offset", "columns", "done")}

    def complete_unit(self, request: dict) -> dict:
        unit = request["unit"]
        self._check_owner(unit.get("generation"))
        name = unit["prefix"] + "manifest.json"
        saved = self.store.get_json(name)
        if saved is not None:
            return {"done": True, "summary": saved["summary"]}
        position = request.get("position", {"rows": 0, "sourceRows": 0, "shardCount": 0, "pages": 0})
        page = self.store.json_page(unit["prefix"] + "chunks/", position.get("cursor"))
        shards = [shard for chunk in page["records"] for shard in chunk["shards"]]
        # Older continuation checkpoints cannot prove sizes for pages already processed.
        parquet_bytes = position.get("parquetBytes", 0 if position["pages"] == 0 else None)
        if parquet_bytes is not None and (type(parquet_bytes) is not int or parquet_bytes < 0):
            raise ValueError("Cost Details completion has an invalid Parquet byte total.")
        for shard in shards:
            size = shard.get("bytes")
            if size is not None and (type(size) is not int or size < 0):
                raise ValueError("Cost Details shard has an invalid Parquet byte count.")
            parquet_bytes = parquet_bytes + size if parquet_bytes is not None and size is not None else None
        page_name = unit["prefix"] + f"manifests/{position['pages']:08d}.json"
        self.store.put_json(page_name, {"shards": shards})
        position = {
            "cursor": page["cursor"], "pages": position["pages"] + 1,
            "rows": position["rows"] + sum(shard["rows"] for shard in shards),
            "sourceRows": position["sourceRows"] + sum(chunk["sourceRows"] for chunk in page["records"]),
            "shardCount": position["shardCount"] + len(shards),
            "parquetBytes": parquet_bytes,
        }
        if page["cursor"]:
            return {"done": False, "position": position}
        if position["rows"] != position["sourceRows"]:
            raise ValueError("Cost Details conversion lost source rows.")
        summary = {key: unit[key] for key in (
            "key", "sourceId", "source", "scope", "month", "start", "end", "prefix", "generation",
        )}
        summary.update(manifest=name, rows=position["rows"], sourceRows=position["sourceRows"],
                       shardCount=position["shardCount"], metric="AmortizedCost",
                       parquetBytes=position["parquetBytes"],
                       updatedAt=datetime.now(timezone.utc).isoformat())
        self.store.put_json(name, {
            "schemaVersion": SCHEMA_VERSION, "metric": "AmortizedCost", "summary": summary,
            "pagePrefix": unit["prefix"] + "manifests/", "pageCount": position["pages"],
        })
        return {"done": True, "summary": summary}

    def publish(self, request: dict) -> dict:
        plan = request["plan"]
        self._check_owner(plan["generation"])
        state, etag = self.store.read_current()
        if state and state.get("generation") not in {plan.get("baseGeneration"), plan["generation"]}:
            raise ValueError("Stale Cost Details publisher; a newer operation owns publication.")
        if not request["summaries"]:
            raise ValueError("Cost Details publication requires at least one completed source/month.")
        snapshots = dict(state["snapshots"]) if state else {}
        retired = list(state.get("retired", [])) if state else []
        if all(snapshots.get(summary["key"], {}).get("prefix") == summary["prefix"]
               for summary in request["summaries"]):
            return {"published": True}
        now = datetime.now(timezone.utc)
        finalization_day = settings.cost_details_finalization_day()
        for candidate in request["summaries"]:
            summary = dict(candidate)
            start = date.fromisoformat(summary["month"] + "-01")
            following = _next_month(start)
            finalized = (summary["start"] == start.isoformat()
                         and summary["end"] == (following - timedelta(days=1)).isoformat()
                         and now.date() >= following.replace(day=finalization_day))
            summary["finalizedAt"] = now.isoformat() if finalized else None
            summary["finalizationReason"] = "calendar-policy" if finalized else None
            summary["updatedAt"] = now.isoformat()
            manifest = self.store.get_json(summary["manifest"])
            if (not manifest or manifest.get("schemaVersion") != SCHEMA_VERSION
                    or manifest.get("metric") != "AmortizedCost" or manifest.get("summary") != candidate):
                raise ValueError("Cost Details publication requires a complete matching AmortizedCost manifest.")
            old = snapshots.get(summary["key"])
            if old and old["prefix"] != summary["prefix"]:
                retired.append({"prefix": old["prefix"]})
            snapshots[summary["key"]] = summary
        self.store.commit_current({
            "schemaVersion": SCHEMA_VERSION, "generation": plan["generation"],
            "metric": "AmortizedCost", "updatedAt": now.isoformat(),
            "snapshots": snapshots, "retired": retired,
        }, etag)
        return {"published": True}

    def cleanup(self, request: dict) -> dict:
        self._check_owner(request.get("runId"))
        return self.store.delete_step(request["prefix"])

    def expire_staging(self, request: dict) -> dict:
        self._check_owner(request["generation"])
        return self.store.expire_staging_step(request["generation"], request.get("cursor"))

    def finish(self, _request: dict) -> dict:
        self._check_owner(_request.get("runId"))
        state, etag = self.store.read_current()
        state = state or {"schemaVersion": SCHEMA_VERSION, "snapshots": {}, "retired": []}
        pending = list(state.get("retired", []))
        reader_pending = False
        if pending:
            entry = pending[0]
            result = self.store.retire_step(entry["prefix"])
            reader_pending = result.get("readerPending", False)
            if result["done"]:
                pending.pop(0)
        state["retired"] = pending
        if "outcomes" in _request:
            state["lastRun"] = _request["outcomes"]
        self.store.commit_current(state, etag)
        return {"status": "completed", "cleanupPending": bool(pending),
                "moreCleanup": bool(pending) and not reader_pending}

    def status(self, _request: dict) -> dict:
        state = self.store.get_json(CURRENT)
        if state and state.get("schemaVersion") != SCHEMA_VERSION:
            raise ValueError("Discard prototype Cost Details data before collecting; no migration is supported.")
        snapshots = list(state["snapshots"].values()) if state else []
        return {
            "hasData": bool(snapshots), "isRefreshEnabled": True,
            "warning": "Preview: raw billing data only. Existing VM and CR usage collectors are unchanged.",
            "lastUpdated": state.get("updatedAt") if state else None,
            "generation": state.get("generation") if state else None,
            "metric": "AmortizedCost", "finalizationDay": settings.cost_details_finalization_day(),
            "retentionMonths": settings.cost_details_retention_months(),
            "containerName": settings.cost_details_blob_container_name(),
            "snapshotCount": len(snapshots),
            "rowCount": sum(entry["rows"] for entry in snapshots),
            "shardCount": sum(entry["shardCount"] for entry in snapshots),
            "coverageStart": min((entry["start"] for entry in snapshots), default=None),
            "coverageEnd": max((entry["end"] for entry in snapshots), default=None),
            "snapshots": snapshots, "outcomes": state.get("lastRun", []) if state else [],
            "cleanupPending": bool(state.get("retired")) if state else False,
        }

    def flush(self, request: dict) -> dict:
        self._check_owner(request["runId"])
        source_id = request.get("sourceId")
        state, etag = self.store.read_current()
        state = state or {"schemaVersion": SCHEMA_VERSION, "snapshots": {}, "retired": []}
        if source_id is not None and state.get("schemaVersion") != SCHEMA_VERSION:
            raise ValueError("Full flush is required to discard prototype Cost Details data.")
        for key, entry in list(state["snapshots"].items()):
            if source_id is None or entry["sourceId"] == source_id:
                state.setdefault("retired", []).append({"prefix": entry["prefix"]})
                del state["snapshots"][key]
        if source_id is None:
            state["schemaVersion"] = SCHEMA_VERSION
            state["metric"] = "AmortizedCost"
        # A flush fences publishers from a recovered/abandoned refresh.
        state["generation"] = request["runId"]
        self.store.commit_current(state, etag)
        result = self.finish({"runId": request["runId"]})
        staging = self.store.expire_staging_step(
            request["runId"], request.get("cursor"), flush=True, source_id=source_id,
        )
        return {"done": not result["moreCleanup"] and staging["cursor"] is None,
                "cursor": staging["cursor"], "dataRemoved": True,
                "cleanupPending": result["cleanupPending"]}


pipeline = CostDetailsPipeline(CostDetailsStore())
