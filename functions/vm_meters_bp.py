"""Several regions at once, one page per step. A region that fails keeps its previous data."""
from __future__ import annotations

import logging
from datetime import timedelta

import azure.durable_functions as df

from services.vm_meters import PIPELINE_ID, pipeline
from ._durable import ReportedError, run_pool, with_run_recording
from ._report_progress import FAILED_TEXT, finish_progress, set_progress, waiting_text

bp = df.Blueprint()
logger = logging.getLogger(__name__)

_RETRY = df.RetryOptions(5000, 3)
_MAX_WAITS = 30
_SOURCE = "Azure public price list"


class _NoAnswer(RuntimeError):
    """Azure stopped answering: other regions would fail in the same way."""


def _call(context, activity: str, request: dict, report_progress, phase: str):
    """Call an activity until Azure answers."""
    for _ in range(_MAX_WAITS + 1):
        report_progress(phase)
        result = yield context.call_activity_with_retry(activity, _RETRY, request)
        if result["status"] == "error":
            raise ReportedError(result["error"])
        if result["status"] == "ok":
            return result
        report_progress(waiting_text(result))
        yield context.create_timer(context.current_utc_datetime + timedelta(seconds=result["retryAfter"]))
    raise _NoAnswer


def _region(context):
    """Read one region. Failures are results, so that the others continue."""
    request = context.get_input()
    try:
        result = {"pages": 0}
        while not result.get("done"):
            result = yield from _call(context, "vm_meters_step", request, lambda phase: None, "")
        return {"status": "ok", "sizes": result["sizes"]}
    except _NoAnswer:
        return {"status": "no_answer"}
    except Exception as exc:  # noqa: BLE001 - only reported errors are written for users
        logger.exception("VM meters collection failed for %s.", request["region"])
        return {"status": "error", "error": str(exc) if isinstance(exc, ReportedError) else "Collection failed."}


def _refresh(context):
    try:
        plan = yield from _call(
            context, "vm_meters_resolve_plan", {"trigger": (context.get_input() or {}).get("trigger")},
            lambda phase: set_progress(context, [], None, phase), "Listing Azure regions",
        )
    except (ReportedError, _NoAnswer) as exc:
        message = str(exc) or "Azure did not return the list of regions."
        return {"status": "failed", "outcomes": [{"source": _SOURCE, "status": "failed", "message": message}]}
    regions = plan["regions"]
    if not regions:
        return {"status": "no_work"}
    sizes, failed, stopped = {}, [], []

    def fractions():
        return [1.0] * len(sizes) + [0.0] * (len(regions) - len(sizes))

    def finished(region, result):
        if isinstance(result, dict) and result["status"] == "ok":
            sizes[region] = result["sizes"]
        elif isinstance(result, dict) and result["status"] == "no_answer":
            stopped.append(region)
        else:
            reason = result["error"] if isinstance(result, dict) else "Collection failed."
            failed.append({"source": region, "status": "failed", "message": f"{reason} {FAILED_TEXT}"})
        return not stopped

    def report(running):
        name = f"{len(sizes)} of {len(regions)} regions"
        set_progress(context, fractions(), name, f"reading {', '.join(running)}" if running else "cleaning up")

    yield from run_pool(
        context, regions, plan["maxConcurrency"],
        lambda region: context.call_sub_orchestrator("vm_meters_region_orchestrator", {
            "runId": context.instance_id, "region": region,
        }), finished, report,
    )
    cleanup_failed = False
    try:
        yield context.call_activity_with_retry("vm_meters_cleanup", _RETRY, {})
    except Exception:  # noqa: BLE001 - the regions are published; the next run cleans up
        logger.exception("VM meters cleanup failed.")
        cleanup_failed = True
    message = f"{len(sizes)} of {len(regions)} regions, {sum(sizes.values()):,} VM sizes"
    if stopped:
        message += ". Azure stopped answering; the next daily run reads the missing regions"
    status = "failed" if not sizes else "partial" if len(sizes) < len(regions) or cleanup_failed else "completed"
    return {
        "status": status, "cleanupFailed": cleanup_failed,
        "outcomes": [{"source": _SOURCE, "status": status, "message": message}, *failed],
        "progress": finish_progress(context, fractions(), status),
    }


def _flush(context):
    yield context.call_activity_with_retry("vm_meters_flush", _RETRY, {})
    return {"status": "completed"}


@bp.orchestration_trigger(context_name="context")
def vm_meters_refresh_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _refresh(context)))


@bp.orchestration_trigger(context_name="context")
def vm_meters_region_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from _region(context))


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
