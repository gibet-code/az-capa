"""The single background job that runs any maintenance task, step by step."""
from __future__ import annotations

import azure.durable_functions as df

from services import maintenance
from ._durable import DurableClientAdapter, with_run_recording

bp = df.Blueprint()


def _message(deleted: dict[str, int]) -> str:
    parts = [f"{count:,} {noun.removesuffix('s') if count == 1 else noun}" for noun, count in deleted.items() if count]
    return f"Deleted {' and '.join(parts)}" if parts else "Nothing to delete"


def _run(context: df.DurableOrchestrationContext, incoming: dict):
    cursor, deleted = incoming.get("cursor"), dict(incoming.get("deleted", {}))
    for _ in range(64):
        step = yield context.call_activity_with_retry(
            "maintenance_step", df.RetryOptions(5000, 3), {"task": incoming["task"], "cursor": cursor},
        )
        for noun, count in step["deleted"].items():
            deleted[noun] = deleted.get(noun, 0) + count
        if step["cursor"] is None:
            return {"status": "completed" if any(deleted.values()) else "no_work",
                    "message": _message(deleted), "deleted": deleted}
        cursor = step["cursor"]
        context.set_custom_status({"complete": None, "label": _message(deleted)})
    context.continue_as_new({**incoming, "cursor": cursor, "deleted": deleted})
    return None


@bp.orchestration_trigger(context_name="context")
def maintenance_orchestrator(context: df.DurableOrchestrationContext):
    incoming = context.get_input()
    return (yield from with_run_recording(context, incoming["task"], _run(context, incoming)))


@bp.activity_trigger(input_name="request")
@bp.durable_client_input(client_name="client")
async def maintenance_step(request: dict, client: df.DurableOrchestrationClient) -> dict:
    step = await maintenance.TASKS[request["task"]](DurableClientAdapter(client), request["cursor"])
    return {"deleted": step.deleted, "cursor": step.cursor}
