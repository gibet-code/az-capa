"""Serial report requests and bounded restartable transfer/conversion activities."""
from __future__ import annotations

from datetime import timedelta

import azure.durable_functions as df

from services.cost_details import pipeline
from ._durable import MAX_PAGE_THROTTLES, with_run_recording

bp = df.Blueprint()


def _retry(context, name: str, request: dict, *, polling: bool = False):
    throttles = 0
    while True:
        result = yield context.call_activity_with_retry(name, df.RetryOptions(5000, 3), request)
        status = result.get("status")
        if status == "pending" and polling:
            throttles = 0
        elif status == "throttled":
            throttles += 1
            if throttles > MAX_PAGE_THROTTLES:
                raise RuntimeError("Cost Details exceeded its consecutive throttle retry budget.")
        elif status == "error":
            raise RuntimeError(result["error"])
        else:
            return result
        yield context.create_timer(context.current_utc_datetime + timedelta(seconds=result["retryAfter"]))


def _refresh(context):
    plan = yield context.call_activity("cost_details_resolve_plan", {})
    if plan["action"] == "fail":
        return {"status": "failed", "reason": plan["reason"], "message": plan["message"]}
    summaries = []
    for index, unit in enumerate(plan["workUnits"]):
        context.set_custom_status({"label": f"Report {index + 1}/{len(plan['workUnits'])}: {unit['month']}",
                                   "percentCompleted": int(100 * index / len(plan["workUnits"]))})
        report = yield from _retry(context, "cost_details_report", {"unit": unit}, polling=True)
        for part in range(report["partCount"]):
            context.set_custom_status({"label": f"Downloading/converting {unit['month']}, part {part + 1}/{report['partCount']}",
                                       "percentCompleted": int(100 * index / len(plan["workUnits"]))})
            yield context.call_sub_orchestrator("cost_details_part_orchestrator", {"unit": unit, "part": part})
        summary = yield context.call_activity_with_retry("cost_details_complete_unit", df.RetryOptions(5000, 3), {"unit": unit})
        summaries.append(summary)
    published = yield context.call_activity_with_retry(
        "cost_details_publish", df.RetryOptions(5000, 3), {"plan": plan, "summaries": summaries},
    )
    for prefix in published["cleanup"]:
        while True:
            result = yield context.call_activity_with_retry(
                "cost_details_cleanup", df.RetryOptions(5000, 3), {"prefix": prefix},
            )
            if result["done"]:
                break
    return (yield context.call_activity("cost_details_finish", {}))


def _part(context):
    request = context.get_input()
    unit, part = request["unit"], request["part"]
    phase = request.get("phase", "transfer")
    position = request.get("position", {"offset": 0})
    for _ in range(128):
        context.set_custom_status({"label": f"{phase}: {unit['month']}, part {part + 1}",
                                   "bytesCompleted": position["offset"]})
        if phase == "transfer":
            position = yield from _retry(context, "cost_details_transfer", {
                "unit": unit, "part": part, "offset": position["offset"], "etag": position.get("etag"),
            })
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
                return {"status": "completed"}
    context.continue_as_new({"unit": unit, "part": part, "phase": phase, "position": position})
    return None


@bp.orchestration_trigger(context_name="context")
def cost_details_part_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from _part(context))


@bp.orchestration_trigger(context_name="context")
def cost_details_refresh_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, "cost_details", _refresh(context)))


def _flush(context):
    while True:
        result = yield context.call_activity("cost_details_flush", {})
        if result["done"]:
            return {"status": "completed"}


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
