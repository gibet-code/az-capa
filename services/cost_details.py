"""Cost Details acquisition: reports, bounded transfer and conversion, publication."""
from __future__ import annotations

import csv
import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from tempfile import TemporaryFile
from time import monotonic

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from clients import cost_details as client
from core import settings
from core.identity import for_backend_operation
from storage.cost_details_store import CURRENT, PREFIX, SCHEMA_VERSION, CostDetailsStore

_BATCH_BYTES = 4 * 1024 * 1024
_BATCH_ROWS = 8192
_ROW_GROUP_BYTES = 16 * 1024 * 1024
_FILE_BYTES = 64 * 1024 * 1024
_FILE_INPUT_BYTES = 512 * 1024 * 1024
_FILE_SECONDS = 45
_MAX_FILE_BYTES = 96 * 1024 * 1024
_DOWNLOAD_CONCURRENCY = 8
_MAX_RECORD_BYTES = 8 * 1024 * 1024
_NUMBERS = {
    "quantity", "cost", "costinbillingcurrency", "costinpricingcurrency", "costinusd",
    "effectiveprice", "unitprice", "paygprice", "paygcostinbillingcurrency", "paygcostinusd",
    "exchangeratepricingtobilling",
}
csv.field_size_limit(_MAX_RECORD_BYTES)


class StoredSchemaError(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "Stored Cost Details data uses another schema version. Flush all sources, then collect again."
        )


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
        result.append({"month": start.strftime("%Y-%m"), "start": start.isoformat(), "end": end.isoformat()})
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
            raise ValueError("Cost Details CSV record exceeds the 8 MiB limit.")
        text = raw.decode("utf-8-sig" if self.offset == 0 else "utf-8")
        self.offset = offset
        return text


def _arrow_batch(rows: list[list[str]], columns: list[str], date_index: int) -> pa.Table:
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
    return pa.table(arrays)


def convert_batch(store, raw_name: str, total: int, offset: int, columns: list[str] | None,
                  output_prefix: str, *, check_owner: Callable[[], None] | None = None) -> dict:
    """Finalize one disk-backed file; only completed records become checkpoints."""
    started = checked = monotonic()

    def renew() -> None:
        nonlocal checked
        now = monotonic()
        if check_owner is not None and now - checked >= 15:
            check_owner()
            checked = now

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
    source_rows = 0
    shards = []
    start = end = None
    with TemporaryFile() as stream:
        writer = None
        group = []
        group_rows = group_bytes = 0
        try:
            while lines.offset < total:
                rows = []
                batch_start = lines.offset
                while (lines.offset < total and len(rows) < _BATCH_ROWS - group_rows
                       and lines.offset - batch_start < _BATCH_BYTES):
                    lines.record_start = lines.offset
                    row = next(reader, None)
                    if row is None:
                        break
                    if not row:
                        continue
                    if len(row) != len(columns):
                        raise ValueError("Cost Details CSV record does not match its header.")
                    rows.append(row)
                renew()
                if rows:
                    table = _arrow_batch(rows, columns, date_index)
                    rows.clear()
                    bounds = pc.min_max(table.column(columns[date_index])).as_py()
                    start = min(start, bounds["min"]) if start else bounds["min"]
                    end = max(end, bounds["max"]) if end else bounds["max"]
                    if writer is None:
                        writer = pq.ParquetWriter(
                            stream, table.schema, compression="snappy", write_statistics=True,
                        )
                    source_rows += table.num_rows
                    group.append(table)
                    group_rows += table.num_rows
                    group_bytes += table.nbytes
                    del table
                    # Preserve compression across small parsing batches without
                    # accumulating their much larger Python row representations.
                    if group_rows >= _BATCH_ROWS or group_bytes >= _ROW_GROUP_BYTES:
                        writer.write_table(pa.concat_tables(group), row_group_size=_BATCH_ROWS)
                        group.clear()
                        group_rows = group_bytes = 0
                if (stream.tell() >= _FILE_BYTES or lines.offset - offset >= _FILE_INPUT_BYTES
                        or monotonic() - started >= _FILE_SECONDS):
                    break
            if group:
                writer.write_table(pa.concat_tables(group), row_group_size=_BATCH_ROWS)
                group.clear()
        finally:
            if writer is not None:
                writer.close()
        if source_rows:
            if stream.tell() > _MAX_FILE_BYTES:
                raise ValueError("Cost Details Parquet exceeds the 96 MiB temporary-file limit.")
            if check_owner is not None:
                check_owner()
            # Include the endpoint: a time-limited retry may finish a different group.
            name = f"{output_prefix}/part-{offset:020d}-{lines.offset:020d}.parquet"
            size = store.put_parquet_file(name, stream, renew=renew)
            shards.append({"blob": name, "start": start.isoformat(), "end": end.isoformat(),
                           "rows": source_rows, "bytes": size})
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
        from storage.billing_sources_store import BillingSourcesStore

        generation = _request["runId"]
        self._check_owner(generation)
        plan_name = f"{PREFIX}plans/{generation}.json"
        saved = self.store.get_json(plan_name)
        if saved is not None:
            return saved
        configuration = BillingSourcesStore().get()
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
            raise StoredSchemaError()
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
        plan = {"action": "load", "generation": generation, "metric": "AmortizedCost", "workUnits": units}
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
            check_owner=lambda: self._check_owner(unit.get("generation")),
        )
        self._check_owner(unit.get("generation"))
        result = self.store.commit_json(checkpoint, result)
        return {key: result[key] for key in ("offset", "columns", "done")}

    def complete_unit(self, request: dict) -> dict:
        unit = request["unit"]
        self._check_owner(unit.get("generation"))
        name = unit["prefix"] + "manifest.json"
        saved = self.store.get_json(name)
        if saved is not None:
            return {"done": True, "summary": saved["summary"]}
        position = request.get("position", {
            "rows": 0, "sourceRows": 0, "shardCount": 0, "parquetBytes": 0, "pages": 0,
        })
        page = self.store.json_page(unit["prefix"] + "chunks/", position.get("cursor"))
        shards = [shard for chunk in page["records"] for shard in chunk["shards"]]
        page_name = unit["prefix"] + f"manifests/{position['pages']:08d}.json"
        self.store.put_json(page_name, {"shards": shards})
        position = {
            "cursor": page["cursor"], "pages": position["pages"] + 1,
            "rows": position["rows"] + sum(shard["rows"] for shard in shards),
            "sourceRows": position["sourceRows"] + sum(chunk["sourceRows"] for chunk in page["records"]),
            "shardCount": position["shardCount"] + len(shards),
            "parquetBytes": position["parquetBytes"] + sum(shard["bytes"] for shard in shards),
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
        if state and state.get("generation") != plan["generation"]:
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
            raise StoredSchemaError()
        snapshots = list(state["snapshots"].values()) if state else []
        return {
            "hasData": bool(snapshots), "isRefreshEnabled": True,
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

    def source_data(self) -> dict[str, dict]:
        """Billing sources holding data, with the periods, size and date of that data."""
        result: dict[str, dict] = {}
        for entry in (self.store.get_json(CURRENT) or {}).get("snapshots", {}).values():
            data = result.setdefault(entry["sourceId"], {
                "source": entry["source"], "coverage": [], "lastUpdated": None, "bytes": 0,
            })
            data["coverage"].append({"start": entry["start"], "end": entry["end"], "bytes": entry["parquetBytes"]})
            data["bytes"] += entry["parquetBytes"]
            data["lastUpdated"] = max(filter(None, (data["lastUpdated"], entry.get("updatedAt"))), default=None)
        for data in result.values():
            data["coverage"].sort(key=lambda period: period["start"])
        return result

    def flush_targets(self) -> list[dict]:
        """What can be flushed: each source, then its months."""
        state = self.store.get_json(CURRENT) or {"schemaVersion": SCHEMA_VERSION, "snapshots": {}}
        if state.get("schemaVersion") != SCHEMA_VERSION:
            raise StoredSchemaError()
        targets: dict[str, dict] = {}
        for key, entry in sorted(state["snapshots"].items()):
            source = entry["source"]
            target = targets.setdefault(entry["sourceId"], {
                "id": entry["sourceId"], "label": source["displayName"], "description": source["displayId"],
                "bytes": 0, "children": [],
            })
            target["bytes"] += entry["parquetBytes"]
            month = date.fromisoformat(entry["month"] + "-01")
            target["children"].append({"id": key, "label": f"{month:%B %Y}", "bytes": entry["parquetBytes"]})
        return sorted(targets.values(), key=lambda target: (target["label"].lower(), target["id"]))

    def flush(self, request: dict) -> dict:
        """Delete everything, or only ``targets``: IDs from :meth:`flush_targets`."""
        self._check_owner(request["runId"])
        # A selection this version doesn't understand must never mean everything.
        if not {"runId", "cursor", "targets"}.issuperset(request):
            raise ValueError("Unknown Cost Details flush selection.")
        targets = request.get("targets")
        state, etag = self.store.read_current()
        state = state or {"schemaVersion": SCHEMA_VERSION, "snapshots": {}, "retired": []}
        if targets is not None and state.get("schemaVersion") != SCHEMA_VERSION:
            raise StoredSchemaError()
        for key, entry in list(state["snapshots"].items()):
            if targets is None or key in targets or entry["sourceId"] in targets:
                state.setdefault("retired", []).append({"prefix": entry["prefix"]})
                del state["snapshots"][key]
        if targets is None:
            state["schemaVersion"] = SCHEMA_VERSION
            state["metric"] = "AmortizedCost"
        # A flush fences publishers from a recovered/abandoned refresh.
        state["generation"] = request["runId"]
        self.store.commit_current(state, etag)
        result = self.finish({"runId": request["runId"]})
        staging = self.store.expire_staging_step(
            request["runId"], request.get("cursor"), flush=True, targets=targets,
        )
        return {"done": not result["moreCleanup"] and staging["cursor"] is None,
                "cursor": staging["cursor"], "dataRemoved": True,
                "cleanupPending": result["cleanupPending"]}


pipeline = CostDetailsPipeline(CostDetailsStore())
