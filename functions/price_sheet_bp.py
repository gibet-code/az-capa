"""One price sheet at a time: report, transfer, one step per file, then publication."""
from __future__ import annotations

import logging
from datetime import timedelta

import azure.durable_functions as df

from services.price_sheet import PIPELINE_ID, pipeline
from ._durable import MAX_PAGE_THROTTLES, ReportedError, wait_for_report, with_run_recording

bp = df.Blueprint()
logger = logging.getLogger(__name__)

_RETRY = df.RetryOptions(5000, 3)


def _collect(context, unit: dict, report_progress):
    """Collect the sheet of one source. Its previous sheet stays in use until the last step."""
    report = yield from wait_for_report(
        context, "price_sheet_report", {"unit": unit}, lambda _: report_progress(0.0, "waiting for Azure"),
    )
    if report["status"] == "unchanged":
        return {"status": "unchanged", "month": report["month"]}
    position = {"offset": 0}
    throttles = 0
    while not position.get("done"):
        report_progress(0.1 + 0.3 * position["offset"] / report["bytes"], "downloading")
        result = yield context.call_activity_with_retry("price_sheet_transfer", _RETRY, {
            "unit": unit, "offset": position["offset"], "etag": position.get("etag"),
        })
        if result["status"] == "error":
            raise ReportedError(result["error"])
        if result["status"] == "throttled":
            throttles += 1
            if throttles > MAX_PAGE_THROTTLES:
                raise RuntimeError("The price sheet exceeded its transfer throttle budget.")
            yield context.create_timer(context.current_utc_datetime + timedelta(seconds=result["retryAfter"]))
            continue
        throttles = 0
        position = result
    files = (yield context.call_activity_with_retry("price_sheet_inspect", _RETRY, {"unit": unit}))["files"]
    for index in range(files):
        report_progress(0.4 + 0.55 * index / files, f"converting file {index + 1} of {files}")
        yield context.call_activity_with_retry("price_sheet_convert", _RETRY, {"unit": unit, "file": index})
    published = yield context.call_activity_with_retry("price_sheet_publish", _RETRY, {
        "unit": unit, "month": report["month"], "files": files,
    })
    return {"status": "completed", "month": report["month"], "message": f"{published['rows']:,} rows"}


def _sweep(context, activity_name: str, request: dict):
    while True:
        result = yield context.call_activity_with_retry(activity_name, _RETRY, request)
        if result["done"]:
            return
        request = {**request, "cursor": result["cursor"]}


def _refresh(context):
    incoming = context.get_input() or {}
    state = incoming.get("collection")
    if state is None:
        plan = yield context.call_activity_with_retry("price_sheet_resolve_plan", _RETRY, {
            "runId": context.instance_id, "trigger": incoming.get("trigger"),
        })
        state = {"units": plan["units"], "outcomes": []}
    units, outcomes = state["units"], state["outcomes"]
    if len(outcomes) < len(units):
        unit = units[len(outcomes)]
        name = unit["source"]["displayName"]

        def report_progress(fraction, phase):
            context.set_custom_status({
                "complete": (len(outcomes) + fraction) / len(units), "label": f"{name} - {phase}",
            })

        report_progress(0.0, "starting")
        try:
            outcome = yield from _collect(context, unit, report_progress)
        except Exception as exc:  # noqa: BLE001 - other sources can still be collected
            # Only reported errors are written for users; the Functions log has the others.
            logger.exception("Price sheet collection failed.")
            reason = str(exc) if isinstance(exc, ReportedError) else "Collection failed."
            outcome = {"status": "failed", "message": f"{reason} The previous price sheet stays in use."}
        outcomes.append({"source": name, "sourceId": unit["source"]["sourceId"], **outcome})
        # Each source starts with a short history.
        context.continue_as_new({**incoming, "collection": state})
        return None
    cleanup_failed = False
    try:
        yield from _sweep(context, "price_sheet_sweep", {"runId": context.instance_id, "cursor": None})
    except Exception:  # noqa: BLE001 - the sheets are published; the next run cleans up
        logger.exception("Price sheet cleanup failed.")
        cleanup_failed = True
    done = [outcome for outcome in outcomes if outcome["status"] != "unchanged"]
    if not done and not cleanup_failed:
        return {"status": "no_work"}
    failed = sum(outcome["status"] == "failed" for outcome in done)
    status = "failed" if done and failed == len(done) else "partial" if failed or cleanup_failed else "completed"
    return {"status": status, "outcomes": done, "cleanupFailed": cleanup_failed}


def _flush(context):
    incoming = context.get_input() or {}
    yield from _sweep(context, "price_sheet_flush", {
        **incoming.get("operationInput", {}), "runId": context.instance_id, "cursor": None,
    })
    return {"status": "completed"}


@bp.orchestration_trigger(context_name="context")
def price_sheet_refresh_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _refresh(context)))


@bp.orchestration_trigger(context_name="context")
def price_sheet_flush_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _flush(context)))


@bp.activity_trigger(input_name="request")
def price_sheet_resolve_plan(request: dict) -> dict:
    return pipeline.resolve_plan(request)


@bp.activity_trigger(input_name="request")
def price_sheet_report(request: dict) -> dict:
    return pipeline.report(request)


@bp.activity_trigger(input_name="request")
def price_sheet_transfer(request: dict) -> dict:
    return pipeline.transfer(request)


@bp.activity_trigger(input_name="request")
def price_sheet_inspect(request: dict) -> dict:
    return pipeline.inspect(request)


@bp.activity_trigger(input_name="request")
def price_sheet_convert(request: dict) -> dict:
    return pipeline.convert(request)


@bp.activity_trigger(input_name="request")
def price_sheet_publish(request: dict) -> dict:
    return pipeline.publish(request)


@bp.activity_trigger(input_name="request")
def price_sheet_sweep(request: dict) -> dict:
    return pipeline.sweep(request)


@bp.activity_trigger(input_name="request")
def price_sheet_flush(request: dict) -> dict:
    return pipeline.flush(request)
