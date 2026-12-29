"""Bounded projection activities with standard dispatcher lifecycle/history."""
from __future__ import annotations

import logging

import azure.durable_functions as df

from services.cost_details_projection import PIPELINE_ID, pipeline
from ._durable import with_run_recording

bp = df.Blueprint()
logger = logging.getLogger(__name__)


def _run(context, *, flush: bool = False):
    incoming = context.get_input() or {}
    progress = incoming.get("projection")
    request = {"runId": context.instance_id}
    if progress is None:
        progress = yield context.call_activity_with_retry(
            "cost_details_projection_flush" if flush else "cost_details_projection_resolve_plan",
            df.RetryOptions(5000, 3), request,
        )
    for _ in range(64):
        context.set_custom_status(progress)
        try:
            result = yield context.call_activity_with_retry(
                "cost_details_projection_step", df.RetryOptions(5000, 3), request,
            )
        except Exception:
            cleanup = progress["phase"] == "cleanup"
            logger.exception("Cost Details projection %s failed.", progress["phase"])
            return {
                "status": "partial" if cleanup else "failed",
                "publishedDataReady": progress["publishedDataReady"],
                "cleanupPending": cleanup, "cleanupFailed": cleanup,
                "message": "Projection cleanup failed." if cleanup else
                           "Projection build failed; previous published generation retained.",
                "progress": {"complete": progress["complete"], "label": "Projection - " + progress["phase"] + " failed"},
            }
        progress = {key: value for key, value in result.items() if key not in {"done", "status"}}
        if result["done"]:
            complete = 1.0 if result["status"] == "completed" else result["complete"]
            if result["status"] == "no_work":
                complete = None
            final_progress = {"complete": complete, "label": "Projection - " + result["status"]}
            context.set_custom_status({**progress, **final_progress})
            return {**result, "progress": final_progress}
    context.continue_as_new({**incoming, "projection": progress})
    return None


@bp.orchestration_trigger(context_name="context")
def cost_details_projection_refresh_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _run(context)))


@bp.orchestration_trigger(context_name="context")
def cost_details_projection_flush_orchestrator(context: df.DurableOrchestrationContext):
    return (yield from with_run_recording(context, PIPELINE_ID, _run(context, flush=True)))


@bp.activity_trigger(input_name="request")
def cost_details_projection_resolve_plan(request: dict) -> dict:
    return pipeline.resolve_plan(request)


@bp.activity_trigger(input_name="request")
def cost_details_projection_step(request: dict) -> dict:
    return pipeline.step_batch(request)


@bp.activity_trigger(input_name="request")
def cost_details_projection_flush(request: dict) -> dict:
    return pipeline.flush(request)
