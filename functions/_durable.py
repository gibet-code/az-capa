"""Shared durable-orchestration bodies for data-collection pipelines.

Durable function *names* are global to the app, so each pipeline registers its
own uniquely-named orchestrator/activity triggers (see the ``*_bp.py`` blueprints).
Those triggers are thin: they ``yield from`` the generators here, passing the
concrete activity names for their pipeline. The refresh page-loop / throttle
logic and the flush delete-recreate loop live here once.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import aiohttp
import azure.durable_functions as df
from azure.durable_functions.models.OrchestrationRuntimeStatus import OrchestrationRuntimeStatus
from azure.durable_functions.models.RpcManagementOptions import RpcManagementOptions

TERMINAL_STATUSES = [
    OrchestrationRuntimeStatus.Completed,
    OrchestrationRuntimeStatus.Failed,
    OrchestrationRuntimeStatus.Canceled,
    OrchestrationRuntimeStatus.Terminated,
]

PURGE_PAGE_SIZE = 100
PURGE_CONCURRENCY = 10
_CONTINUATION_HEADER = "x-ms-continuation-token"

# A page that keeps throttling past this many consecutive waits is treated as a
# hard failure (bounds a pathological loop while tolerating long 429 back-offs).
MAX_PAGE_THROTTLES = 60

# After deleting a table, Azure Storage reserves the name (~40s) before it can be
# recreated. Wait it out with durable timers instead of blocking an activity.
FLUSH_RETRY_SECONDS = 10
FLUSH_MAX_ATTEMPTS = 30


class ReportedError(RuntimeError):
    """A message built by our clients, so without signed URLs."""


def wait_for_report(context: df.DurableOrchestrationContext, activity_name: str, request: dict, on_wait):
    """Call a report activity until its status is neither ``pending`` nor ``throttled``."""
    throttles = 0
    polls = 0
    deadline = context.current_utc_datetime + timedelta(hours=24)
    while True:
        result = yield context.call_activity_with_retry(activity_name, df.RetryOptions(5000, 3), request)
        status = result.get("status")
        if status == "pending":
            polls += 1
            if polls > 720:
                raise RuntimeError("The billing report exceeded its polling budget.")
            throttles = 0
        elif status == "throttled":
            throttles += 1
            if throttles > MAX_PAGE_THROTTLES:
                raise RuntimeError("The billing report exceeded its consecutive throttle retry budget.")
        elif status == "error":
            raise ReportedError(result["error"])
        else:
            return result
        due = context.current_utc_datetime + timedelta(seconds=result["retryAfter"])
        if due > deadline:
            raise RuntimeError("The billing report exceeded its 24-hour wait budget.")
        on_wait(result)
        yield context.create_timer(due)


def run_pool(context: df.DurableOrchestrationContext, items: list, limit: int, start, finished, report):
    """Run a task per item, at most ``limit`` at once, starting the next one as soon as a slot is free.

    ``start(item)`` returns the task. ``finished(item, result)`` returns False to start no more
    items; those already running still finish. ``report(items)`` gets the running items.
    """
    waiting, running = list(items), []

    def fill():
        started = []
        while waiting and len(running) < limit:
            item = waiting.pop(0)
            started.append(start(item))
            running.append((started[-1], item))
        report([item for _, item in running])
        return started

    fill()
    while running:
        yield context.task_any([task for task, _ in running])
        done = [entry for entry in running if entry[0].is_completed]
        running[:] = [entry for entry in running if not entry[0].is_completed]
        for task, item in done:
            if not finished(item, task.result):
                waiting.clear()
        started = fill()
        if started:
            # Durable must save the new tasks before they race with those already running.
            timer = context.create_timer(context.current_utc_datetime + timedelta(seconds=1))
            yield context.task_any([timer, *started])


def run_catalogue_refresh(
    context: df.DurableOrchestrationContext,
    activity_name: str,
    *,
    max_attempts: int = 5,
):
    """Run one catalogue refresh activity with bounded durable retry timers."""
    attempt = 0
    while True:
        result = yield context.call_activity(activity_name, {})
        if result.get("status") not in ("throttled", "transient"):
            break
        attempt += 1
        if attempt >= max_attempts:
            return {"status": "failed", "reason": "exceeded max transient retries"}
        delay = max(result.get("retryAfter", 5), min(5 * (2 ** (attempt - 1)), 120))
        yield context.create_timer(context.current_utc_datetime + timedelta(seconds=delay))

    if result.get("status") != "ok":
        return {"status": "failed", "reason": result.get("error") or "catalogue refresh failed"}
    return {**result, "status": "completed"}


def run_refresh(context: df.DurableOrchestrationContext, names: dict):
    """Resolve a plan, run its deletions + page loads, and advance state on success.

    ``names`` maps the logical steps to this pipeline's activity names:
    ``resolve``, ``delete_subscriptions``, ``fetch_page``, ``write_state``.
    Rolling-refresh plans additionally call ``reconcile`` after complete retrieval.
    """
    plan = yield context.call_activity(names["resolve"], {})
    if plan["action"] == "fail":
        return {"status": "failed", "reason": plan["reason"], "message": plan["message"]}

    deleted_rows = 0
    if plan.get("deletions"):
        d = yield context.call_activity(names["delete_subscriptions"], plan["deletions"])
        deleted_rows = d.get("deleted", 0)

    work_units = plan["workUnits"]
    streams = plan["streams"]
    version = {"projectionVersion": plan["projectionVersion"]} if "projectionVersion" in plan else {}

    # Serial by design: the Cost Management binding limit is a GLOBAL request
    # count, so concurrent scopes/pages just throttle each other. Each work unit
    # runs each stream's pages one at a time, waiting out 429s with a durable
    # timer and persisting every page as it lands.
    results = []
    for index, item in enumerate(work_units):
        refresh = (
            {"refreshId": f"{context.instance_id}:{index}", "subscriptionIds": item["subscriptionIds"]}
            if plan.get("reconcile") else {}
        )
        outcome = {"scope": item["scope"], "start": item["start"], "end": item["end"], "success": True, "upserted": 0}
        for stream in streams:
            next_link = None
            throttles = 0
            while True:
                page_input = {
                    "scope": item["scope"],
                    "start": item["start"],
                    "end": item["end"],
                    "filter": item["filter"],
                    "exportType": stream["exportType"],
                    "aggs": stream["aggs"],
                    "kind": stream["kind"],
                    "grouping": stream.get("grouping"),
                    "nextLink": next_link,
                    **version,
                    **refresh,
                }
                res = yield context.call_activity(names["fetch_page"], page_input)
                status = res.get("status")
                if status == "throttled":
                    throttles += 1
                    if throttles > MAX_PAGE_THROTTLES:
                        outcome["success"] = False
                        outcome["error"] = "exceeded max throttle retries"
                        break
                    due = context.current_utc_datetime + timedelta(seconds=res.get("retryAfter", 20))
                    yield context.create_timer(due)
                    continue
                if status == "error":
                    outcome["success"] = False
                    outcome["error"] = res.get("error")
                    break
                throttles = 0
                outcome["upserted"] += res.get("upserted", 0)
                next_link = res.get("nextLink")
                if not next_link:
                    break
            if not outcome["success"]:
                break
        if outcome["success"] and refresh:
            reconciled = yield context.call_activity(
                names["reconcile"],
                {"start": item["start"], "end": item["end"], **version, **refresh},
            )
            deleted_rows += reconciled["deleted"]
        results.append(outcome)

    failures = [r for r in results if not r.get("success")]
    state_written = False
    publication = {}
    if not failures:
        # Advance coverage only when every work unit fully succeeded; the plan is
        # idempotent, so a failed run can simply be re-issued.
        new_state = {
            **plan["newState"],
            **({"collectionRunId": context.instance_id} if version else {}),
        }
        publication = yield context.call_activity(names["write_state"], new_state)
        state_written = True

    if not failures:
        status = "completed"
    elif len(failures) == len(results):
        status = "failed"
    else:
        status = "partial"

    return {
        "status": status,
        "action": plan["reason"],
        "workUnits": len(work_units),
        "deletedRows": deleted_rows,
        "upserted": sum(r.get("upserted", 0) for r in results),
        "failed": len(failures),
        "stateWritten": state_written,
        **({"warning": publication["warning"]} if publication.get("warning") else {}),
        **({"legacyRowsDeleted": publication["legacyRowsDeleted"]} if "legacyRowsDeleted" in publication else {}),
    }


def run_flush(context: df.DurableOrchestrationContext, names: dict):
    """Delete the usage tables, then wait out the reservation window and recreate.

    ``names`` maps to this pipeline's activity names: ``flush_delete``,
    ``flush_ensure``.
    """
    deleted = yield context.call_activity(names["flush_delete"], {})

    # Recreation 409s ("TableBeingDeleted") until Azure releases the name (~40s);
    # wait it out with durable timers. Azurite recreates immediately (0 waits).
    ready = False
    attempts = 0
    while attempts < FLUSH_MAX_ATTEMPTS:
        result = yield context.call_activity(names["flush_ensure"], {})
        if result.get("ready"):
            ready = True
            break
        attempts += 1
        due = context.current_utc_datetime + timedelta(seconds=FLUSH_RETRY_SECONDS)
        yield context.create_timer(due)

    return {
        "deletedTables": deleted.get("deleted", []),
        "recreated": ready,
        "waitAttempts": attempts,
    }


# ── Data-collection scheduler adapter + run recording ─────────────────────────
# The dispatcher service stays free of Durable SDK types; this adapter bridges the
# concrete client to its DurableClient protocol.
from services.data_collection.dispatcher import RunStatus  # noqa: E402


class DurableClientAdapter:
    """Adapt ``df.DurableOrchestrationClient`` to the dispatcher's ``DurableClient``."""

    def __init__(self, client: df.DurableOrchestrationClient) -> None:
        self._client = client

    async def start_new(self, orchestrator: str, instance_id: str, client_input: dict | None = None) -> None:
        await self._client.start_new(orchestrator, instance_id=instance_id, client_input=client_input or {})

    async def get_status(self, instance_id: str) -> RunStatus | None:
        status = await self._client.get_status(
            instance_id, show_history=False, show_history_output=False, show_input=False
        )
        if status is None or status.runtime_status is None:
            return None
        return RunStatus(
            runtime_status=status.runtime_status.value,
            custom_status=status.custom_status,
            output=status.output,
        )

    async def purge_finished(self, before: datetime, page: str | None) -> tuple[int, str | None]:
        """Delete one page of finished jobs, with their activities and large messages.

        Returns how many were deleted and the next page, or None after the last one.
        Sub-orchestrations are jobs of their own, so they are counted too.

        Deleting by period in one request is not bounded: past 4 minutes the client gives
        up and closes the connections shared by every other Durable call of the app.
        """
        ids, following = await self._finished_page(before, page)
        slots = asyncio.Semaphore(PURGE_CONCURRENCY)

        async def purge(instance_id: str) -> int:
            async with slots:
                return (await self._client.purge_instance_history(instance_id)).instances_deleted

        return sum(await asyncio.gather(*map(purge, ids))), following

    async def _finished_page(self, before: datetime, page: str | None) -> tuple[list[str], str | None]:
        # The SDK's own query drops the continuation token, so it only ever sees one page.
        url = RpcManagementOptions(created_time_to=before, runtime_status=TERMINAL_STATUSES).to_url(
            self._client._orchestration_bindings.rpc_base_url,
        )
        headers = {_CONTINUATION_HEADER: page} if page else {}
        async with aiohttp.ClientSession(raise_for_status=True) as session:
            async with session.get(f"{url}&showInput=false&top={PURGE_PAGE_SIZE}", headers=headers) as response:
                jobs = await response.json(content_type=None)
                return [job["instanceId"] for job in jobs], response.headers.get(_CONTINUATION_HEADER) or None


def with_run_recording(context: df.DurableOrchestrationContext, pipeline_id: str, body):
    """Wrap an orchestrator body so it closes its run-history row on every exit.

    Calls the shared ``record_run_outcome`` activity on both the success and the
    caught-exception path; the dispatcher tick reconciler is the backstop for runs
    that die before reaching here. Continue-as-new keeps the same run open.
    """
    try:
        result = yield from body
    except Exception as exc:
        yield context.call_activity(
            "record_run_outcome",
            {
                "pipeline": pipeline_id,
                "instanceId": context.instance_id,
                "outcome": "failed",
                "summary": {"error": str(exc)[:500]},
            },
        )
        raise
    if context.will_continue_as_new:
        return result
    outcome = result.get("status") if isinstance(result, dict) else None
    yield context.call_activity(
        "record_run_outcome",
        {
            "pipeline": pipeline_id,
            "instanceId": context.instance_id,
            "outcome": outcome or "completed",
            "summary": result if isinstance(result, dict) else None,
        },
    )
    return result
