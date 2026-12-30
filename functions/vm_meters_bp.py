"""One region at a time, one page per step. A region that fails keeps its previous data."""
from __future__ import annotations

import logging
from datetime import timedelta

import azure.durable_functions as df

from services.vm_meters import PIPELINE_ID, pipeline
from ._durable import ReportedError, with_run_recording
from ._report_progress import FAILED_TEXT, finish_progress, set_progress, waiting_text

bp = df.Blueprint()
logger = logging.getLogger(__name__)

_RETRY = df.RetryOptions(5000, 3)
_MAX_WAITS = 30
_SOURCE = "Azure public price list"


class _NoAnswer(RuntimeError):
    """Azure stopped answering: other regions would fail in the same way."""


def _collect(context, request: dict, report_progress):
    waits = pages = 0
    while True:
        report_progress(f"reading page {pages + 1}")
        result = yield context.call_activity_with_retry("vm_meters_step", _RETRY, request)
        if result["status"] == "error":
            raise ReportedError(result["error"])
        if result["status"] == "throttled":
            waits += 1
            if waits > _MAX_WAITS:
                raise _NoAnswer
            report_progress(waiting_text(result))
            yield context.create_timer(context.current_utc_datetime + timedelta(seconds=result["retryAfter"]))
            continue
        if result["done"]:
            return result["sizes"]
        waits, pages = 0, result["pages"]


def _refresh(context):
    incoming = context.get_input() or {}
    state = incoming.get("collection")
    if state is None:
        plan = yield context.call_activity_with_retry("vm_meters_resolve_plan", _RETRY, {"trigger": incoming.get("trigger")})
        if plan.get("error"):
            return {"status": "failed", "outcomes": [{"source": _SOURCE, "status": "failed", "message": plan["error"]}]}
        state = {"regions": plan["regions"], "index": 0, "sizes": 0, "failed": [], "stopped": False}
    regions, index = state["regions"], state["index"]
    if not regions:
        return {"status": "no_work"}

    def fractions():
        read = state["index"] - len(state["failed"])
        return [1.0] * read + [0.0] * (len(regions) - read)

    if index < len(regions) and not state["stopped"]:
        region = regions[index]
        try:
            sizes = yield from _collect(
                context, {"runId": context.instance_id, "region": region},
                lambda phase: set_progress(context, fractions(), region, phase),
            )
            state["sizes"] += sizes
            state["index"] += 1
        except _NoAnswer:
            state["stopped"] = True
        except Exception as exc:  # noqa: BLE001 - other regions can still be read
            logger.exception("VM meters collection failed for %s.", region)
            reason = str(exc) if isinstance(exc, ReportedError) else "Collection failed."
            state["failed"].append({"source": region, "status": "failed", "message": f"{reason} {FAILED_TEXT}"})
            state["index"] += 1
        # Each region starts with a short history.
        context.continue_as_new({**incoming, "collection": state})
        return None
    cleanup_failed = False
    try:
        yield context.call_activity_with_retry("vm_meters_cleanup", _RETRY, {})
    except Exception:  # noqa: BLE001 - the regions are published; the next run cleans up
        logger.exception("VM meters cleanup failed.")
        cleanup_failed = True
    read = index - len(state["failed"])
    message = f"{read} of {len(regions)} regions, {state['sizes']:,} VM sizes"
    if state["stopped"]:
        message += ". Azure stopped answering; the next daily run reads the missing regions"
    status = "failed" if not read else "partial" if read < len(regions) or cleanup_failed else "completed"
    return {
        "status": status, "cleanupFailed": cleanup_failed,
        "outcomes": [{"source": _SOURCE, "status": status, "message": message}, *state["failed"]],
        "progress": finish_progress(context, fractions(), status),
    }


def _flush(context):
    yield context.call_activity_with_retry("vm_meters_flush", _RETRY, {})
    return {"status": "completed"}


@bp.orchestration_trigger(context_name="context")
def vm_meters_refresh_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _refresh(context)))


@bp.orchestration_trigger(context_name="context")
def vm_meters_flush_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _flush(context)))


@bp.activity_trigger(input_name="request")
def vm_meters_resolve_plan(request: dict) -> dict:
    return pipeline.resolve_plan(request)


@bp.activity_trigger(input_name="request")
def vm_meters_step(request: dict) -> dict:
    return pipeline.step(request)


@bp.activity_trigger(input_name="request")
def vm_meters_cleanup(request: dict) -> dict:
    return pipeline.cleanup(request)


@bp.activity_trigger(input_name="request")
def vm_meters_flush(request: dict) -> dict:
    return pipeline.flush(request)
