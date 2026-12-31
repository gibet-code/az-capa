"""One price sheet at a time. A failed one keeps its previous prices."""
from __future__ import annotations

import logging

import azure.durable_functions as df

from services.price_sheet_projection import PIPELINE_ID, pipeline
from ._durable import with_run_recording
from ._report_progress import FAILED_TEXT, finish_progress, report_name, set_progress

bp = df.Blueprint()
logger = logging.getLogger(__name__)

_RETRY = df.RetryOptions(5000, 3)


def _refresh(context):
    request = {"runId": context.instance_id}
    units = (yield context.call_activity_with_retry("price_sheet_projection_resolve_plan", _RETRY, request))["units"]
    if not units:
        return {"status": "no_work"}
    fractions, outcomes = [0.0] * len(units), []
    for index, unit in enumerate(units):
        set_progress(context, fractions, report_name(unit["name"], unit["month"]), "reading VM prices")
        try:
            built = yield context.call_activity_with_retry("price_sheet_projection_build", _RETRY, unit)
            fractions[index] = 1.0
            outcome = {"status": "completed", "month": built["month"], "message": f"{built['meters']:,} VM meters"}
        except Exception:  # noqa: BLE001 - other sources can still be projected
            logger.exception("Price sheet projection failed.")
            outcome = {"status": "failed", "month": unit["month"], "message": f"Projection failed. {FAILED_TEXT}"}
        outcomes.append({"source": unit["name"], "sourceId": unit["sourceId"], **outcome})
    cleanup_failed = False
    try:
        yield context.call_activity_with_retry("price_sheet_projection_cleanup", _RETRY, request)
    except Exception:  # noqa: BLE001 - the prices are published; the next run cleans up
        logger.exception("Price sheet projection cleanup failed.")
        cleanup_failed = True
    failed = sum(outcome["status"] == "failed" for outcome in outcomes)
    status = "failed" if failed == len(outcomes) else "partial" if failed or cleanup_failed else "completed"
    return {"status": status, "outcomes": outcomes, "cleanupFailed": cleanup_failed,
            "progress": finish_progress(context, fractions, status)}


def _flush(context):
    yield context.call_activity_with_retry("price_sheet_projection_flush", _RETRY, {"runId": context.instance_id})
    return {"status": "completed"}


@bp.orchestration_trigger(context_name="context")
def price_sheet_projection_refresh_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _refresh(context)))


@bp.orchestration_trigger(context_name="context")
def price_sheet_projection_flush_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _flush(context)))


@bp.activity_trigger(input_name="request")
def price_sheet_projection_resolve_plan(request: dict) -> dict:
    return pipeline.resolve_plan(request)


@bp.activity_trigger(input_name="request")
def price_sheet_projection_build(request: dict) -> dict:
    return pipeline.build(request)


@bp.activity_trigger(input_name="request")
def price_sheet_projection_cleanup(request: dict) -> dict:
    return pipeline.cleanup(request)


@bp.activity_trigger(input_name="request")
def price_sheet_projection_flush(request: dict) -> dict:
    return pipeline.flush(request)
