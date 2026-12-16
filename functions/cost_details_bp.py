"""Serial report requests and bounded restartable transfer/conversion activities."""
from __future__ import annotations

from datetime import timedelta

import azure.durable_functions as df

from core.formatting import format_storage_size
from services.cost_details import pipeline
from ._durable import MAX_PAGE_THROTTLES, with_run_recording

bp = df.Blueprint()


def _retry(context, name: str, request: dict, *, polling: bool = False, on_wait=None):
    throttles = 0
    polls = 0
    deadline = context.current_utc_datetime + timedelta(hours=24)
    while True:
        result = yield context.call_activity_with_retry(name, df.RetryOptions(5000, 3), request)
        status = result.get("status")
        if status == "pending" and polling:
            polls += 1
            if polls > 720:
                raise RuntimeError("Cost Details exceeded its report polling budget.")
            throttles = 0
        elif status == "throttled":
            throttles += 1
            if throttles > MAX_PAGE_THROTTLES:
                raise RuntimeError("Cost Details exceeded its consecutive throttle retry budget.")
        elif status == "error":
            raise RuntimeError(result["error"])
        else:
            return result
        due = context.current_utc_datetime + timedelta(seconds=result["retryAfter"])
        if due > deadline:
            raise RuntimeError("Cost Details exceeded its 24-hour wait budget.")
        if on_wait:
            on_wait(result)
        yield context.create_timer(due)


def workflow_progress(fractions: list[float], *, complete: bool = False) -> int:
    if not fractions:
        return 0
    percent = round(100 * sum(fractions) / len(fractions))
    return min(100 if complete else 99, percent)


def _progress(context, state, unit, phase, completed=0, total=0):
    source = unit.get("source", {}).get("displayName", unit.get("sourceId", "Cost Details"))
    context.set_custom_status({
        "label": f"Estimated workflow completion - {source} - {unit.get('month', '')} - {phase}"
                 + (f" - {format_storage_size(completed)} / {format_storage_size(total)}" if total else ""),
        "percentCompleted": workflow_progress(state["fractions"]),
        "complete": workflow_progress(state["fractions"]) / 100,
        "sourceId": unit.get("sourceId"), "month": unit.get("month"), "phase": phase,
        "lastProgressAt": context.current_utc_datetime.isoformat(),
    })


def _refresh(context):
    incoming = context.get_input() or {}
    state = incoming.get("acquisition")
    if state is None:
        plan = yield context.call_activity_with_retry(
            "cost_details_resolve_plan", df.RetryOptions(5000, 3), {"runId": context.instance_id},
        )
        state = {"plan": plan, "index": 0, "fractions": [0.0] * len(plan["workUnits"]), "outcomes": []}
    plan = state["plan"]
    steps = 0
    while state["index"] < len(plan["workUnits"]) or state.get("stage") in {"publish", "cleanup"}:
        stage = state.get("stage", "acquire")
        if stage != "acquire":
            pending = state.get("pending", [])
            if not pending:
                state["stage"] = "acquire"
                state["sourceFailed"] = False
                continue
            active = pending[0]
            unit = plan["workUnits"][active["index"]]
            published = stage == "cleanup"
            try:
                if state.get("sourceFailed"):
                    for entry in pending:
                        skipped = plan["workUnits"][entry["index"]]
                        state["outcomes"].append({
                            "sourceId": skipped["sourceId"], "month": skipped["month"], "status": "failed",
                            "publishedDataReady": False,
                            "message": "Source publication withheld because another planned month failed.",
                        })
                    state["pending"] = []
                elif stage == "publish":
                    _progress(context, state, unit, "Atomic source publication")
                    yield context.call_activity_with_retry("cost_details_publish", df.RetryOptions(5000, 3), {
                        "plan": plan, "summaries": [entry["summary"] for entry in pending],
                    })
                    for entry in pending:
                        state["fractions"][entry["index"]] = .98
                    state["stage"] = "cleanup"
                else:
                    _progress(context, state, unit, "Published - cleanup")
                    suffix = ("raw/", "private/", "chunks/")[state.get("cleanupIndex", 0)]
                    cleaned = yield context.call_activity_with_retry(
                        "cost_details_cleanup", df.RetryOptions(5000, 3),
                        {"prefix": unit["prefix"] + suffix, "runId": plan["generation"]},
                    )
                    if cleaned["done"]:
                        state["cleanupIndex"] = state.get("cleanupIndex", 0) + 1
                    if state.get("cleanupIndex", 0) == 3:
                        state["fractions"][active["index"]] = 1.0
                        state["outcomes"].append({
                            "sourceId": unit["sourceId"], "month": unit["month"], "status": "completed",
                        })
                        pending.pop(0)
                        state["cleanupIndex"] = 0
            except Exception:
                for entry in pending:
                    failed_unit = plan["workUnits"][entry["index"]]
                    state["outcomes"].append({
                        "sourceId": failed_unit["sourceId"], "month": failed_unit["month"], "status": "failed",
                        "publishedDataReady": published,
                        "message": "Published data ready; cleanup failed." if published else
                                   "Source publication failed; previous committed data retained.",
                    })
                state["pending"] = []
                state["cleanupIndex"] = 0
                _progress(context, state, unit, "Cleanup failed" if published else "Source publication failed")
            steps += 1
            if steps >= 64:
                context.continue_as_new({**incoming, "acquisition": state})
                return None
            continue
        index = state["index"]
        unit = plan["workUnits"][index]
        try:
            if "report" not in state:
                _progress(context, state, unit, "Preparation")
                state["report"] = yield from _retry(
                    context, "cost_details_report", {"unit": unit}, polling=True,
                    on_wait=lambda result: _progress(context, state, unit,
                        f"Preparation - {result['status']}; retry in {result['retryAfter']}s"),
                )
                state["fractions"][index] = .10
                state["part"] = 0
                state["downloaded"] = 0
                state["converted"] = 0
            report = state["report"]
            total = sum(report["partBytes"])
            while state["part"] < report["partCount"]:
                part = state["part"]
                result = yield context.call_sub_orchestrator("cost_details_part_orchestrator", {
                    "unit": unit, "part": part, "position": state.get("position", {"offset": 0}),
                    "phase": state.get("phase", "transfer"), "budget": 1,
                })
                if result.get("waiting"):
                    state["throttles"] = state.get("throttles", 0) + 1
                    if state["throttles"] > MAX_PAGE_THROTTLES:
                        raise RuntimeError("Cost Details exceeded its transfer throttle budget.")
                    _progress(context, state, unit,
                              f"Download - part {part + 1}/{report['partCount']} - throttled; retry in {result['retryAfter']}s")
                    yield context.create_timer(context.current_utc_datetime + timedelta(seconds=result["retryAfter"]))
                    steps += 1
                    if steps >= 64:
                        context.continue_as_new({**incoming, "acquisition": state})
                        return None
                    continue
                state["throttles"] = 0
                state["position"] = result["position"]
                state["phase"] = result["phase"]
                downloaded = state["downloaded"] + result["downloaded"]
                converted = state["converted"] + result["converted"]
                state["fractions"][index] = .10 + (.45 * downloaded + .40 * converted) / total
                _progress(context, state, unit,
                          f"{'Conversion' if result['phase'] == 'convert' else 'Download'} - part {part + 1}/{report['partCount']}",
                          converted if result["phase"] == "convert" else downloaded, total)
                if result["done"]:
                    state["downloaded"] += report["partBytes"][part]
                    state["converted"] += report["partBytes"][part]
                    state["part"] += 1
                    state.pop("position", None)
                    state.pop("phase", None)
                steps += 1
                if steps >= 64:
                    context.continue_as_new({**incoming, "acquisition": state})
                    return None
            while "summary" not in state:
                state["fractions"][index] = .95
                _progress(context, state, unit, "Validation")
                position = state.get("assemblyPosition")
                completed = yield context.call_activity_with_retry(
                    "cost_details_complete_unit", df.RetryOptions(5000, 3),
                    {"unit": unit, **({"position": position} if position else {})},
                )
                if completed["done"]:
                    state["summary"] = completed["summary"]
                else:
                    state["assemblyPosition"] = completed["position"]
                steps += 1
                if steps >= 64:
                    context.continue_as_new({**incoming, "acquisition": state})
                    return None
            state["fractions"][index] = .96
            state.setdefault("pending", []).append({"index": index, "summary": state["summary"]})
        except Exception:
            # Do not place SDK exception text (potentially containing signed URLs) in public status.
            state["sourceFailed"] = True
            state["outcomes"].append({"sourceId": unit["sourceId"], "month": unit["month"],
                                      "status": "failed", "publishedDataReady": False,
                                      "message": "Acquisition failed; previous committed data retained."})
            _progress(context, state, unit, "Failed - previous committed data retained")
        for key in ("report", "part", "position", "phase", "downloaded", "converted", "throttles",
                    "assemblyPosition", "summary"):
            state.pop(key, None)
        state["index"] += 1
        if (state["index"] == len(plan["workUnits"])
                or plan["workUnits"][state["index"]]["sourceId"] != unit["sourceId"]):
            state["stage"] = "publish"
        steps += 1
        if steps >= 64:
            context.continue_as_new({**incoming, "acquisition": state})
            return None
    _progress(context, state, {}, "Cleanup")
    cleanup_failed = False
    try:
        while not state.get("gcDone"):
            expired = yield context.call_activity("cost_details_expire_staging", {
                "generation": plan["generation"], "cursor": state.get("gcCursor"),
            })
            state["gcCursor"] = expired["cursor"]
            state["gcDone"] = not expired["cursor"]
            steps += 1
            if steps >= 64:
                context.continue_as_new({**incoming, "acquisition": state})
                return None
        while True:
            finished = yield context.call_activity("cost_details_finish", {
                "outcomes": state["outcomes"], "runId": plan["generation"],
            })
            if not finished["moreCleanup"]:
                break
            steps += 1
            if steps >= 64:
                context.continue_as_new({**incoming, "acquisition": state})
                return None
    except Exception:
        cleanup_failed = True
        finished = {"cleanupPending": True}
    failed = sum(item["status"] == "failed" for item in state["outcomes"])
    status = "failed" if failed and failed == len(state["outcomes"]) else "partial" if failed else "completed"
    if finished["cleanupPending"]:
        status = "failed" if status == "failed" else "partial"
    if not plan["workUnits"] and not finished["cleanupPending"]:
        return {"status": "no_work"}
    progress = {
        "complete": workflow_progress(state["fractions"], complete=status == "completed") / 100,
        "label": "Estimated workflow completion - " + ("Completed" if status == "completed" else "Incomplete; see source/month outcomes"),
    }
    context.set_custom_status({**progress, "percentCompleted": round(progress["complete"] * 100)})
    return {"status": status, "outcomes": state["outcomes"], "cleanupPending": finished["cleanupPending"],
            "cleanupFailed": cleanup_failed, "progress": progress}


def _part(context):
    request = context.get_input()
    unit, part = request["unit"], request["part"]
    phase = request.get("phase", "transfer")
    position = request.get("position", {"offset": 0})
    for _ in range(request.get("budget", 128)):
        context.set_custom_status({"label": f"{phase}: {unit['month']}, part {part + 1}",
                                   "bytesCompleted": position["offset"]})
        if phase == "transfer":
            transfer_request = {
                "unit": unit, "part": part, "offset": position["offset"], "etag": position.get("etag"),
            }
            if "budget" in request:
                position = yield context.call_activity_with_retry(
                    "cost_details_transfer", df.RetryOptions(5000, 3), transfer_request,
                )
                if position.get("status") == "throttled":
                    return {"waiting": True, "retryAfter": position["retryAfter"]}
                if position.get("status") == "error":
                    raise RuntimeError(position["error"])
            else:
                position = yield from _retry(context, "cost_details_transfer", transfer_request)
            if position["done"]:
                phase = "convert"
                position = {"offset": 0, "total": position["total"]}
        else:
            total = position["total"]
            position = yield context.call_activity_with_retry(
                "cost_details_convert", df.RetryOptions(5000, 3), {
                    "unit": unit, "part": part, "offset": position["offset"],
                    "columns": position.get("columns"), "total": total,
                },
            )
            position["total"] = total
            if position["done"]:
                return {"status": "completed", "done": True, "phase": "convert", "position": position,
                        "downloaded": total, "converted": total}
    if "budget" in request:
        total = position.get("total", 0)
        return {"done": False, "phase": phase, "position": position,
                "downloaded": total if phase == "convert" else position["offset"],
                "converted": position["offset"] if phase == "convert" else 0}
    context.continue_as_new({"unit": unit, "part": part, "phase": phase, "position": position})
    return None


@bp.orchestration_trigger(context_name="context")
def cost_details_part_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from _part(context))


@bp.orchestration_trigger(context_name="context")
def cost_details_refresh_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, "cost_details", _refresh(context)))


def _flush(context):
    incoming = context.get_input() or {}
    request = {**incoming.get("operationInput", {}), "runId": context.instance_id,
               "cursor": incoming.get("flushCursor")}
    for _ in range(64):
        result = yield context.call_activity_with_retry(
            "cost_details_flush", df.RetryOptions(5000, 3), request,
        )
        if result["done"]:
            return {"status": "partial" if result.get("cleanupPending") else "completed", **result}
        request["cursor"] = result.get("cursor")
    context.continue_as_new({**incoming, "flushCursor": request["cursor"]})
    return None


@bp.orchestration_trigger(context_name="context")
def cost_details_flush_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, "cost_details", _flush(context)))


@bp.activity_trigger(input_name="request")
def cost_details_resolve_plan(request: dict) -> dict:
    return pipeline.resolve_plan(request)


@bp.activity_trigger(input_name="request")
def cost_details_report(request: dict) -> dict:
    return pipeline.report(request)


@bp.activity_trigger(input_name="request")
def cost_details_transfer(request: dict) -> dict:
    return pipeline.transfer(request)


@bp.activity_trigger(input_name="request")
def cost_details_convert(request: dict) -> dict:
    return pipeline.convert(request)


@bp.activity_trigger(input_name="request")
def cost_details_complete_unit(request: dict) -> dict:
    return pipeline.complete_unit(request)


@bp.activity_trigger(input_name="request")
def cost_details_publish(request: dict) -> dict:
    return pipeline.publish(request)


@bp.activity_trigger(input_name="request")
def cost_details_cleanup(request: dict) -> dict:
    return pipeline.cleanup(request)


@bp.activity_trigger(input_name="request")
def cost_details_finish(request: dict) -> dict:
    return pipeline.finish(request)


@bp.activity_trigger(input_name="request")
def cost_details_flush(request: dict) -> dict:
    return pipeline.flush(request)


@bp.activity_trigger(input_name="request")
def cost_details_expire_staging(request: dict) -> dict:
    return pipeline.expire_staging(request)
