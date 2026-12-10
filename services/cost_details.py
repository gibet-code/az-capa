"""Preview acquisition and bounded conversion; existing usage projections are untouched."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import pyarrow as pa
import pyarrow.parquet as pq

from clients import cost_details as client
from clients.cost_management import build_scope
from core import settings
from core.identity import for_backend_operation
from services.usage_refresh import _resolve_scope
from storage.cost_details_store import CURRENT, PREFIX, CostDetailsStore

_BATCH_BYTES = 4 * 1024 * 1024
_MAX_RECORD_BYTES = 8 * 1024 * 1024
_MAX_ROWS = 10_000
_NUMBERS = {
    "quantity", "cost", "costinbillingcurrency", "costinpricingcurrency", "costinusd",
    "effectiveprice", "unitprice", "paygprice", "paygcostinbillingcurrency", "paygcostinusd",
    "exchangeratepricingtobilling",
}
csv.field_size_limit(_MAX_RECORD_BYTES)


def _next_month(value: date) -> date:
    return (value.replace(day=28) + timedelta(days=4)).replace(day=1)


def monthly_windows(today: date, cutoff: date, finalization_day: int, snapshots: dict) -> list[dict]:
    current = today.replace(day=1)
    previous = (current - timedelta(days=1)).replace(day=1)
    months = {current, previous}
    months.update(date.fromisoformat(key + "-01") for key, entry in snapshots.items() if not entry.get("finalizedAt"))
    result = []
    for start in sorted(months):
        if start > cutoff:
            continue
        following = _next_month(start)
        end = min(cutoff, following - timedelta(days=1))
        closes_on = following.replace(day=finalization_day)
        existing = snapshots.get(start.strftime("%Y-%m"), {})
        if (
            existing.get("finalizedAt") and date.fromisoformat(existing["finalizedAt"]) >= closes_on
            and existing.get("end") == (following - timedelta(days=1)).isoformat()
        ):
            continue
        result.append({
            "month": start.strftime("%Y-%m"), "start": start.isoformat(), "end": end.isoformat(),
            "finalizedAt": today.isoformat() if today >= closes_on and end == following - timedelta(days=1) else None,
        })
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
                  output_prefix: str, subscriptions: list[str] | None = None) -> dict:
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
    if subscriptions is not None and "subscriptionid" not in lower:
        raise ValueError("Scoped Cost Details CSV is missing SubscriptionId.")
    allowed = None if subscriptions is None else {value.lower() for value in subscriptions}
    groups: dict[str, list[list[str]]] = defaultdict(list)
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
        if allowed is not None and row[lower.index("subscriptionid")].strip().lower() not in allowed:
            continue
        day = _billing_date(row[date_index]).isoformat()
        groups[day].append(row)
    shards = []
    for day, rows in sorted(groups.items()):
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
        pq.write_table(table, buffer, compression="snappy", row_group_size=1024, write_statistics=True)
        data = buffer.getvalue()
        name = f"{output_prefix}/billing_date={day}/part-{offset:020d}.parquet"
        store.put_parquet(name, data)
        shards.append({"blob": name, "date": day, "rows": len(rows), "bytes": len(data)})
    if lines.offset <= offset and offset < total:
        raise ValueError("Cost Details conversion made no progress.")
    return {"offset": lines.offset, "columns": columns, "sourceRows": source_rows,
            "shards": shards, "done": lines.offset == total}


class CostDetailsPipeline:
    def __init__(self, store: CostDetailsStore) -> None:
        self.store = store

    def resolve_plan(self, _request: dict) -> dict:
        identity = for_backend_operation()
        scope = _resolve_scope(identity)
        if scope["subs"] == []:
            return {"action": "fail", "reason": "empty scope",
                    "message": "The app scope contains no subscriptions."}
        metric = settings.cost_details_metric()
        day = settings.cost_details_finalization_day()
        lag = settings.cost_finalization_lag_days()
        if not 0 <= lag <= 28:
            raise ValueError("Cost Details requires COST_FINALIZATION_LAG_DAYS between 0 and 28.")
        fingerprint = hashlib.sha256(json.dumps(
            {"scope": scope, "metric": metric}, sort_keys=True,
        ).encode()).hexdigest()
        state = self.store.get_json(CURRENT)
        if state and state["fingerprint"] != fingerprint:
            return {"action": "fail", "reason": "configuration changed",
                    "message": "Flush Cost details (preview) before changing its scope or cost basis."}
        today = datetime.now(timezone.utc).date()
        cutoff = today - timedelta(days=lag)
        scopes = [build_scope(scope["method"], sub, scope["billingAccount"], scope["billingProfile"])
                  for sub in scope["subs"]] if scope["method"] == settings.METHOD_PER_SUB else [
                      build_scope(scope["method"], billing_account_id=scope["billingAccount"],
                                  billing_profile_id=scope["billingProfile"]),
                  ]
        generation = uuid.uuid4().hex
        units = []
        snapshots = state["snapshots"] if state else {}
        for arm_scope in scopes:
            scope_key = hashlib.sha256(arm_scope.encode()).hexdigest()[:16]
            existing = {entry["month"]: entry for entry in snapshots.values() if entry["scope"] == arm_scope}
            for window in monthly_windows(today, cutoff, day, existing):
                key = f"{scope_key}/{window['month']}"
                units.append({
                    **window, "key": key, "scope": arm_scope,
                    "prefix": f"{PREFIX}runs/{generation}/{key}/", "metric": metric,
                    "subscriptions": scope["subs"],
                })
        return {"action": "load", "generation": generation, "fingerprint": fingerprint,
                "metric": metric, "workUnits": units}

    def report(self, request: dict) -> dict:
        unit = request["unit"]
        name = unit["prefix"] + "private/report.json"
        receipt = self.store.get_json(name)
        if receipt and receipt["status"] == "ok":
            return {"status": "ok", "partCount": len(receipt["parts"])}
        result = client.request_report(
            unit["scope"], for_backend_operation().get_token(), unit["start"], unit["end"],
            unit["metric"], receipt.get("pollUrl") if receipt else None,
        )
        if result["status"] in {"ok", "pending"}:
            self.store.put_json(name, result)
        return {key: value for key, value in result.items() if key not in {"parts", "pollUrl"}} | (
            {"partCount": len(result["parts"])} if result["status"] == "ok" else {}
        )

    def transfer(self, request: dict) -> dict:
        unit = request["unit"]
        receipt = self.store.get_json(unit["prefix"] + "private/report.json")
        part = receipt["parts"][request["part"]]
        offset = request["offset"]
        result = client.download_range(part["url"], offset, part["bytes"], request.get("etag"))
        if result["status"] != "ok":
            return result
        data = result["data"]
        self.store.stage_range(
            unit["prefix"] + f"raw/{request['part']}.csv", offset, data,
            part["bytes"], client.TRANSFER_BYTES,
        )
        return {"status": "ok", "offset": offset + len(data), "total": part["bytes"],
                "etag": result["etag"], "done": offset + len(data) == part["bytes"]}

    def convert(self, request: dict) -> dict:
        unit, part, offset = request["unit"], request["part"], request["offset"]
        checkpoint = unit["prefix"] + f"chunks/{part}/{offset:020d}.json"
        saved = self.store.get_json(checkpoint)
        if saved is not None:
            return {key: saved[key] for key in ("offset", "columns", "done")}
        result = convert_batch(
            self.store, unit["prefix"] + f"raw/{part}.csv", request["total"], offset,
            request.get("columns"), unit["prefix"] + f"parquet/source={part}",
            unit["subscriptions"],
        )
        self.store.put_json(checkpoint, result)
        return {key: result[key] for key in ("offset", "columns", "done")}

    def complete_unit(self, request: dict) -> dict:
        unit = request["unit"]
        name = unit["prefix"] + "manifest.json"
        saved = self.store.get_json(name)
        if saved is not None:
            return saved["summary"]
        shards = []
        source_rows = 0
        for chunk in self.store.json_records(unit["prefix"] + "chunks/"):
            shards.extend(chunk["shards"])
            source_rows += chunk["sourceRows"]
        summary = {key: unit[key] for key in ("key", "scope", "month", "start", "end", "finalizedAt", "prefix")}
        summary.update(manifest=name, rows=sum(shard["rows"] for shard in shards),
                       sourceRows=source_rows, shardCount=len(shards))
        self.store.put_json(name, {
            "schemaVersion": 1, "metric": unit["metric"], "summary": summary, "shards": shards,
        })
        return summary

    def publish(self, request: dict) -> dict:
        plan = request["plan"]
        state = self.store.get_json(CURRENT)
        if state and state["generation"] == plan["generation"]:
            return {"cleanup": state["cleanup"]}
        snapshots = dict(state["snapshots"]) if state else {}
        cleanup = list(state.get("cleanup", [])) if state else []
        for summary in request["summaries"]:
            old = snapshots.get(summary["key"])
            if old:
                cleanup.append(old["prefix"])
            snapshots[summary["key"]] = summary
            cleanup.extend(summary["prefix"] + suffix for suffix in ("raw/", "private/", "chunks/"))
        self.store.put_json(CURRENT, {
            "schemaVersion": 1, "generation": plan["generation"], "fingerprint": plan["fingerprint"],
            "metric": plan["metric"], "updatedAt": datetime.now(timezone.utc).isoformat(),
            "snapshots": snapshots, "cleanup": cleanup,
        })
        return {"cleanup": cleanup}

    def cleanup(self, request: dict) -> dict:
        return self.store.delete_step(request["prefix"])

    def finish(self, _request: dict) -> dict:
        state = self.store.get_json(CURRENT)
        state["cleanup"] = []
        self.store.put_json(CURRENT, state)
        return {"status": "completed", "generation": state["generation"],
                "shards": sum(entry["shardCount"] for entry in state["snapshots"].values())}

    def status(self, _request: dict) -> dict:
        state = self.store.get_json(CURRENT)
        snapshots = list(state["snapshots"].values()) if state else []
        return {
            "hasData": state is not None, "isRefreshEnabled": True,
            "warning": "Preview: raw billing data only. Existing VM and CR usage collectors are unchanged.",
            "lastUpdated": state["updatedAt"] if state else None,
            "generation": state["generation"] if state else None,
            "metric": settings.cost_details_metric(), "finalizationDay": settings.cost_details_finalization_day(),
            "containerName": settings.cost_details_blob_container_name(),
            "snapshotCount": len(snapshots),
            "rowCount": sum(entry["rows"] for entry in snapshots),
            "shardCount": sum(entry["shardCount"] for entry in snapshots),
            "coverageStart": min((entry["start"] for entry in snapshots), default=None),
            "coverageEnd": max((entry["end"] for entry in snapshots), default=None),
        }

    def flush(self, _request: dict) -> dict:
        return self.store.delete_step(PREFIX)


pipeline = CostDetailsPipeline(CostDetailsStore())
