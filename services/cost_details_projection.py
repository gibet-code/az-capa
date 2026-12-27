"""Incremental VM-category projection of the complete committed input set."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from functools import partial
from tempfile import TemporaryFile
from time import monotonic

import pyarrow as pa
import pyarrow.parquet as pq

from services.cost_details_projection_schema import (
    BATCH_ROWS, SCHEMA, SCHEMA_VERSION, TRANSFORM_VERSION, extract_evidence, project_batch, resolve_columns,
    vm_row_mask,
)
from services.cost_details_reader import CostDetailsReader
from storage.cost_details_projection_store import PREFIX, CostDetailsProjectionStore

PIPELINE_ID = "cost_details_projection"
_ACTIVITY_STEPS = 16
_ACTIVITY_SECONDS = 20
_ROW_GROUP_BYTES = 16 * 1024 * 1024
_RETIREMENT_GRACE = timedelta(hours=24)


class _Activity(ExitStack):
    def __init__(self, inputs: CostDetailsReader) -> None:
        super().__init__()
        self.state: dict | None = None
        self.input = self.enter_context(inputs.open())


class CostDetailsProjectionPipeline:
    def __init__(self, store: CostDetailsProjectionStore, inputs: CostDetailsReader, *,
                 check_owner: Callable[[str], None] | None = None) -> None:
        if check_owner is None:
            from services.data_collection.dispatcher import DataCollectionDispatcher

            check_owner = partial(DataCollectionDispatcher().assert_operation_owner, PIPELINE_ID)
        self.store = store
        self.inputs = inputs
        self.check_owner = check_owner

    @staticmethod
    def _checkpoint(run_id: str) -> str:
        return f"{PREFIX}runs/{run_id}/checkpoint.json"

    @staticmethod
    def _check_versions(state: dict) -> None:
        if state["phase"] != "cleanup" and (
            state.get("schemaVersion", 1) != SCHEMA_VERSION
            or state.get("transformVersion", 1) != TRANSFORM_VERSION
        ):
            raise ValueError("Projection checkpoint uses different rules; start a new projection refresh.")

    def _owned(self, run_id: str) -> tuple[dict, str | None]:
        self.check_owner(run_id)
        root, etag = self.store.read_current()
        if not root or root["generation"] != run_id:
            raise ValueError("Stale projection writer; a newer operation owns publication.")
        return root, etag

    def resolve_plan(self, request: dict) -> dict:
        run_id = request["runId"]
        self.check_owner(run_id)
        saved = self.store.read_checkpoint(self._checkpoint(run_id))
        if saved is not None:
            self._owned(run_id)
            self._check_versions(saved)
            return self._progress(saved)
        # Errors must propagate: an unreadable root/configuration is not an empty input set.
        captured = self.inputs.capture()
        snapshots, configuration = captured.snapshots, captured.source_settings
        root, etag = self.store.read_current()
        root = root or {"dataset": None, "retired": []}
        old = root.get("dataset")
        versions_match = bool(old and old["schemaVersion"] == SCHEMA_VERSION
                              and old["transformVersion"] == TRANSFORM_VERSION)
        state = {
            "runId": run_id, "phase": "reconcile", "inputs": snapshots,
            "schemaVersion": SCHEMA_VERSION, "transformVersion": TRANSFORM_VERSION,
            "configuration": configuration, "keys": sorted(snapshots), "index": 0,
            "contributions": {}, "old": old if versions_match else None,
            "changed": not versions_match or old["inputs"] != snapshots
                       or old["sourceSettings"] != configuration
                       or not self.store.exists(old["manifest"]),
            "fractions": [0.0] * len(snapshots), "publishedDataReady": False,
        }
        # Fence stale activities without replacing the currently served dataset.
        root["generation"] = run_id
        self.check_owner(run_id)
        self.store.commit_current(root, etag)
        self.store.put_json(self._checkpoint(run_id), state)
        return self._progress(state)

    def _progress(self, state: dict) -> dict:
        fractions = state["fractions"]
        complete = .95 * sum(fractions) / len(fractions) if fractions else None
        if state["phase"] == "cleanup" and state["changed"]:
            complete = .98
        return {
            "phase": state["phase"], "complete": complete,
            "label": f"Projection - {state['phase']} - {state['index']}/{len(state['keys'])} source/months",
            "publishedDataReady": state["publishedDataReady"],
        }

    def _start_build(self, state: dict, key: str) -> None:
        state["changed"] = True
        state["building"] = {
            "input": state["inputs"][key],
            "prefix": f"{PREFIX}runs/{state['runId']}/contributions/{key}/",
            "pageCount": 0, "rows": 0, "parquetBytes": 0,
        }
        state["inputCursor"] = None

    def _advance(self, state: dict, key: str, contribution: dict) -> None:
        state["contributions"][key] = contribution
        state["fractions"][state["index"]] = 1.0
        state["index"] += 1
        for field in ("building", "inputCursor", "validationPage", "validatedRows"):
            state.pop(field, None)

    def _reconcile_step(self, state: dict, activity: _Activity) -> None:
        if state["index"] == len(state["keys"]):
            state["phase"] = "publish"
            return
        key = state["keys"][state["index"]]
        source = state["inputs"][key]
        old = (state["old"] or {}).get("contributions", {}).get(key)
        if "building" not in state:
            if old and old["input"] == source:
                page_index = state.get("validationPage", 0)
                if page_index < old["pageCount"]:
                    page = self.store.get_json(old["prefix"] + f"pages/{page_index:08d}.json")
                    if page is not None and all(self.store.shard_available(shard) for shard in page["shards"]):
                        state["validationPage"] = page_index + 1
                        state["validatedRows"] = state.get("validatedRows", 0) + sum(
                            shard["rows"] for shard in page["shards"]
                        )
                        state["fractions"][state["index"]] = (page_index + 1) / max(1, old["pageCount"])
                        return
                elif state.get("validatedRows", 0) == old["rows"]:
                    self._advance(state, key, old)
                    return
            self._start_build(state, key)
        self._build_step(state, key, activity)

    def _build_step(self, state: dict, key: str, activity: _Activity) -> None:
        contribution = state["building"]
        source = contribution["input"]
        with activity.input.step(source, state["inputCursor"]) as chunk:
            if chunk.complete:
                self._advance(state, key, contribution)
                return
            if chunk.schema is not None:
                output = contribution["prefix"] + f"parquet/{contribution['pageCount']:08d}.parquet"
                rows, start, end = 0, None, None
                columns = resolve_columns(chunk.schema.names)
                names = [name for candidates in columns.values() for name in candidates]
                with TemporaryFile() as stream:
                    with pq.ParquetWriter(stream, SCHEMA, compression="snappy", write_statistics=True) as writer:
                        pending = []
                        pending_rows = pending_bytes = 0
                        for batch in chunk.batches(columns=names):
                            projected = project_batch(batch, columns)
                            if projected.num_rows != batch.num_rows:
                                raise ValueError("Projection lost source rows.")
                            projected = projected.filter(vm_row_mask(batch, columns))
                            if not projected.num_rows:
                                continue
                            projected = extract_evidence(projected)
                            days = projected.column("Date").to_pylist()
                            if days:
                                start = min(start, min(days)) if start else min(days)
                                end = max(end, max(days)) if end else max(days)
                            rows += projected.num_rows
                            offset = 0
                            while offset < projected.num_rows:
                                piece = projected.slice(offset, BATCH_ROWS - pending_rows)
                                pending.append(piece)
                                pending_rows += piece.num_rows
                                pending_bytes += piece.nbytes
                                offset += piece.num_rows
                                if pending_rows == BATCH_ROWS or pending_bytes >= _ROW_GROUP_BYTES:
                                    writer.write_table(
                                        pa.Table.from_batches(pending, schema=SCHEMA), row_group_size=BATCH_ROWS,
                                    )
                                    pending.clear()
                                    pending_rows = pending_bytes = 0
                        if pending:
                            writer.write_table(
                                pa.Table.from_batches(pending, schema=SCHEMA), row_group_size=BATCH_ROWS,
                            )
                    if rows:
                        self._owned(state["runId"])
                        size = self.store.put_parquet_file(output, stream, renew=chunk.renew)
                if rows:
                    self.store.put_json(contribution["prefix"] + f"pages/{contribution['pageCount']:08d}.json", {
                        "shards": [{"blob": output, "rows": rows, "bytes": size,
                                    "start": start.isoformat() if start else None,
                                    "end": end.isoformat() if end else None}],
                    })
                    contribution["pageCount"] += 1
                    contribution["rows"] += rows
                    contribution["parquetBytes"] += size
            state["inputCursor"] = chunk.cursor
            state["fractions"][state["index"]] = max(state["fractions"][state["index"]], chunk.progress)

    def _publish(self, state: dict) -> None:
        root, etag = self._owned(state["runId"])
        if state["changed"]:
            now = datetime.now(timezone.utc).isoformat()
            prefix = f"{PREFIX}runs/{state['runId']}/"
            dataset = {
                "generation": state["runId"], "schemaVersion": SCHEMA_VERSION,
                "transformVersion": TRANSFORM_VERSION, "metric": "AmortizedCost",
                "manifest": prefix + "manifest.json", "inputs": state["inputs"],
                "sourceSettings": state["configuration"], "contributions": state["contributions"],
                "updatedAt": now,
            }
            if not root.get("dataset") or root["dataset"]["generation"] != state["runId"]:
                dataset = self.store.commit_json(dataset["manifest"], dataset)
                if root.get("dataset"):
                    root.setdefault("retired", []).append({**root["dataset"], "retiredAt": now})
                root["dataset"] = dataset
                self.check_owner(state["runId"])
                self.store.commit_current(root, etag)
        state["publishedDataReady"] = bool(root.get("dataset"))
        state["phase"] = "cleanup"

    def _cleanup(self, state: dict) -> dict:
        root, etag = self._owned(state["runId"])
        pending = root.get("retired", [])
        cutoff = datetime.now(timezone.utc) - _RETIREMENT_GRACE
        eligible = None
        for index, retired in enumerate(pending):
            if "flushBefore" in state:
                eligible = index
                break
            if not retired.get("retiredAt"):
                raise ValueError("Retired projection lacks a retirement timestamp; flush and rebuild the projection.")
            if datetime.fromisoformat(retired["retiredAt"]) <= cutoff:
                eligible = index
                break
        if eligible is not None:
            retired = pending[eligible]
            protected = ([root["dataset"]] if root.get("dataset") else []) + [
                item for index, item in enumerate(pending) if index != eligible
            ]
            result = self.store.retire_step(retired, protected)
            if result["done"]:
                pending.pop(eligible)
            elif result.get("releasedPrefix"):
                retired["contributions"] = {
                    key: item for key, item in retired["contributions"].items()
                    if item["prefix"] != result["releasedPrefix"]
                }
            self._owned(state["runId"])
            self.store.commit_current(root, etag)
            return {"done": False, **self._progress(state)}
        expired = self.store.expire_staging_step(
            state["runId"], state.get("gcCursor"), flush_before=state.get("flushBefore"),
        )
        state["gcCursor"] = expired["cursor"]
        if expired["cursor"]:
            return {"done": False, **self._progress(state)}
        return {"done": True, "status": "completed" if state["changed"] else "no_work",
                "cleanupPending": bool(pending), **self._progress(state)}

    def step(self, request: dict) -> dict:
        with _Activity(self.inputs) as activity:
            return self._step(request, activity)

    def _step(self, request: dict, activity: _Activity) -> dict:
        run_id = request["runId"]
        self._owned(run_id)
        if activity.state is None:
            activity.state = self.store.read_checkpoint(self._checkpoint(run_id))
            if activity.state is None:
                raise ValueError("The projection checkpoint is missing.")
        state = activity.state
        self._check_versions(state)
        if state["phase"] == "reconcile":
            self._reconcile_step(state, activity)
        elif state["phase"] == "publish":
            self._publish(state)
        elif state["phase"] == "cleanup":
            result = self._cleanup(state)
            self._owned(run_id)
            self.store.put_json(self._checkpoint(run_id), state)
            return result
        else:
            raise ValueError("Invalid projection checkpoint phase.")
        self._owned(run_id)
        self.store.put_json(self._checkpoint(run_id), state)
        return {"done": False, **self._progress(state)}

    def step_batch(self, request: dict) -> dict:
        """Amortize Durable dispatch, retaining a checkpoint after every logical step."""
        started = monotonic()
        with _Activity(self.inputs) as activity:
            for index in range(_ACTIVITY_STEPS):
                result = self._step(request, activity)
                if (result["done"] or result["phase"] != "reconcile"
                        or monotonic() - started >= _ACTIVITY_SECONDS):
                    break
        return {**result, "activitySteps": index + 1,
                "activitySeconds": round(monotonic() - started, 3)}

    def flush(self, request: dict) -> dict:
        run_id = request["runId"]
        self.check_owner(run_id)
        saved = self.store.read_checkpoint(self._checkpoint(run_id))
        if saved:
            self._owned(run_id)
            return {"done": False, **self._progress(saved)}
        root, etag = self.store.read_current()
        root = root or {"dataset": None, "retired": []}
        now = datetime.now(timezone.utc)
        flush_before = now.replace(microsecond=0).isoformat()
        if root.get("dataset"):
            root.setdefault("retired", []).append({**root["dataset"], "retiredAt": now.isoformat()})
        root.update(generation=run_id, dataset=None)
        self.check_owner(run_id)
        self.store.commit_current(root, etag)
        state = {
            "runId": run_id, "phase": "cleanup", "keys": [], "index": 0,
            "fractions": [], "changed": True, "publishedDataReady": False, "flushBefore": flush_before,
        }
        self.store.put_json(self._checkpoint(run_id), state)
        return {"done": False, **self._progress(state)}

    def status(self, _request: dict) -> dict:
        root, _ = self.store.read_current()
        dataset = (root or {}).get("dataset")
        contributions = dataset["contributions"] if dataset else {}
        return {
            "hasData": bool(dataset), "isRefreshEnabled": True,
            "generation": dataset["generation"] if dataset else None,
            "lastUpdated": dataset["updatedAt"] if dataset else None,
            "metric": "AmortizedCost", "schemaVersion": dataset["schemaVersion"] if dataset else SCHEMA_VERSION,
            "transformVersion": dataset["transformVersion"] if dataset else TRANSFORM_VERSION,
            "snapshotCount": len(contributions),
            "rowCount": sum(item["rows"] for item in contributions.values()),
            "shardCount": sum(item["pageCount"] for item in contributions.values()),
            "parquetBytes": sum(item["parquetBytes"] for item in contributions.values()),
            "snapshots": list(dataset["inputs"].values()) if dataset else [],
            "sourceSettings": dataset["sourceSettings"] if dataset else None,
            "cleanupPending": bool((root or {}).get("retired")),
        }


pipeline = CostDetailsProjectionPipeline(CostDetailsProjectionStore(), CostDetailsReader())
