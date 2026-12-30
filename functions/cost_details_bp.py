"""Serial report requests and bounded restartable transfer/conversion activities."""
from __future__ import annotations

from datetime import timedelta

import azure.durable_functions as df

from services.cost_details import pipeline
from ._durable import MAX_PAGE_THROTTLES, ReportedError, wait_for_report, with_run_recording
from ._report_progress import (
    CHECKING, CLEANING, FAILED_TEXT, PUBLISHING, READY, finish_progress, report_fraction, report_name,
    set_progress, transfer_text, waiting_text,
)

bp = df.Blueprint()


def _progress(context, state, unit, phase):
    set_progress(context, state["fractions"], report_name(unit["source"]["displayName"], unit["month"]), phase)


def _outcome(unit, status, published, message):
    return {"source": unit["source"]["displayName"], "sourceId": unit["sourceId"], "month": unit["month"],
            "status": status, "publishedDataReady": published, "message": message}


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
                        state["outcomes"].append(_outcome(
                            plan["workUnits"][entry["index"]], "failed", False,
                            f"Not published because another month of this source failed. {FAILED_TEXT}",
                        ))
                    state["pending"] = []
                elif stage == "publish":
                    _progress(context, state, unit, "publishing")
                    yield context.call_activity_with_retry("cost_details_publish", df.RetryOptions(5000, 3), {
                        "plan": plan, "summaries": [entry["summary"] for entry in pending],
                    })
                    for entry in pending:
                        state["fractions"][entry["index"]] = CLEANING
                    state["stage"] = "cleanup"
                else:
                    _progress(context, state, unit, "cleaning up")
                    suffix = ("raw/", "private/", "chunks/")[state.get("cleanupIndex", 0)]
                    cleaned = yield context.call_activity_with_retry(
                        "cost_details_cleanup", df.RetryOptions(5000, 3),
                        {"prefix": unit["prefix"] + suffix, "runId": plan["generation"]},
                    )
                    if cleaned["done"]:
                        state["cleanupIndex"] = state.get("cleanupIndex", 0) + 1
                    if state.get("cleanupIndex", 0) == 3:
                        state["fractions"][active["index"]] = 1.0
                        state["outcomes"].append(_outcome(unit, "completed", True, f"{active['summary']['rows']:,} rows"))
                        pending.pop(0)
                        state["cleanupIndex"] = 0
            except Exception:
                for entry in pending:
                    state["outcomes"].append(_outcome(
                        plan["workUnits"][entry["index"]], "failed", published,
                        "The new data is in use, but cleanup failed." if published else f"Publication failed. {FAILED_TEXT}",
                    ))
                state["pending"] = []
                state["cleanupIndex"] = 0
                _progress(context, state, unit, "cleanup failed" if published else "publication failed")
            steps += 1
            if steps >= 64:
                context.continue_as_new({**incoming, "acquisition": state})
                return None
            continue
        index = state["index"]
        unit = plan["workUnits"][index]
        try:
            if "report" not in state:
                _progress(context, state, unit, "requesting the report")
                state["report"] = yield from wait_for_report(
                    context, "cost_details_report", {"unit": unit},
                    lambda result: _progress(context, state, unit, waiting_text(result)),
                )
                state["fractions"][index] = READY
                state["part"] = 0
                state["downloaded"] = 0
                state["converted"] = 0
            report = state["report"]
            total = sum(report["partBytes"])
            while state["part"] < report["partCount"]:
                part = state["part"]
                converting = state.get("phase") == "convert"
                before = state["converted" if converting else "downloaded"]
                _progress(context, state, unit, transfer_text(
                    "converting" if converting else "downloading", "part", part, report["partCount"],
                    before + state.get("position", {"offset": 0})["offset"], total,
                ))
                result = yield context.call_sub_orchestrator("cost_details_part_orchestrator", {
                    "unit": unit, "part": part, "position": state.get("position", {"offset": 0}),
                    "phase": state.get("phase", "transfer"),
                })
                if result.get("error"):
                    raise ReportedError(result["error"])
                if result.get("waiting"):
                    state["throttles"] = state.get("throttles", 0) + 1
                    if state["throttles"] > MAX_PAGE_THROTTLES:
                        raise RuntimeError("Cost Details exceeded its transfer throttle budget.")
                    _progress(context, state, unit, waiting_text({**result, "status": "throttled"}))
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
                state["fractions"][index] = report_fraction(downloaded, converted, total)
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
                state["fractions"][index] = CHECKING
                _progress(context, state, unit, "checking")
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
            state["fractions"][index] = PUBLISHING
            state.setdefault("pending", []).append({"index": index, "summary": state["summary"]})
        except Exception as exc:
            # Only reported errors are written for users; the Functions log has the others.
            reason = str(exc) if isinstance(exc, ReportedError) else "Collection failed."
            state["sourceFailed"] = True
            state["outcomes"].append(_outcome(unit, "failed", False, f"{reason} {FAILED_TEXT}"))
            _progress(context, state, unit, "failed")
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
    set_progress(context, state["fractions"], None, "Cleaning up")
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
    return {"status": status, "outcomes": state["outcomes"], "cleanupPending": finished["cleanupPending"],
            "cleanupFailed": cleanup_failed, "progress": finish_progress(context, state["fractions"], status)}


def _part(context):
    """One bounded transfer or conversion step of a report part."""
    request = context.get_input()
    unit, part, phase, position = request["unit"], request["part"], request["phase"], request["position"]
    context.set_custom_status({"label": f"{phase}: {unit['month']}, part {part + 1}",
                               "bytesCompleted": position["offset"]})
    if phase == "transfer":
        position = yield context.call_activity_with_retry("cost_details_transfer", df.RetryOptions(5000, 3), {
            "unit": unit, "part": part, "offset": position["offset"], "etag": position.get("etag"),
        })
        if position["status"] == "throttled":
            return {"waiting": True, "retryAfter": position["retryAfter"]}
        if position["status"] == "error":
            return {"error": position["error"]}
        if not position["done"]:
            return {"done": False, "phase": phase, "position": position,
                    "downloaded": position["offset"], "converted": 0}
        phase, position = "convert", {"offset": 0, "total": position["total"]}
        return {"done": False, "phase": phase, "position": position,
                "downloaded": position["total"], "converted": 0}
    total = position["total"]
    position = yield context.call_activity_with_retry("cost_details_convert", df.RetryOptions(5000, 3), {
        "unit": unit, "part": part, "offset": position["offset"],
        "columns": position.get("columns"), "total": total,
    })
    return {"done": position["done"], "phase": phase, "position": {**position, "total": total},
            "downloaded": total, "converted": position["offset"]}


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
