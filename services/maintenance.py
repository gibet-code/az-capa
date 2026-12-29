"""Maintenance tasks: regular deletion of data nobody needs any more.

The data-collection scheduler runs them. To add one, write its function here and
add it to ``TASKS`` and to the registry.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from core import settings
from services.odcr_plan_runs import service as plan_service
from storage.scheduler_history_store import SchedulerHistoryStore

_JOB_SLICE = timedelta(hours=6)
_IDLE_SLICES = 4


class JobHistory(Protocol):
    async def purge_finished(self, start: datetime, end: datetime) -> int: ...


@dataclass(frozen=True)
class Step:
    """One bounded piece of work. ``deleted`` counts by plural noun, as shown to users."""

    deleted: dict[str, int]
    # Passed to the next step; None when the task is finished.
    cursor: dict | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def expired_plans(_jobs: JobHistory, _cursor: dict | None) -> Step:
    deleted, more = await asyncio.to_thread(plan_service.delete_expired)
    return Step({"plans": deleted}, {} if more else None)


async def run_history(jobs: JobHistory, cursor: dict | None) -> Step:
    """Delete old background jobs, newest first and by slices, then the rows about them.

    A usual day has about a thousand jobs, but a first run can face months of them.
    """
    cutoff = _now() - timedelta(days=settings.data_collection_history_retention_days())
    end = datetime.fromisoformat(cursor["before"]) if cursor else cutoff
    idle = cursor["idle"] if cursor else 0
    if idle < _IDLE_SLICES:
        start = end - _JOB_SLICE
        deleted = await jobs.purge_finished(start, end)
        return Step({"background jobs": deleted},
                    {"before": start.isoformat(), "idle": 0 if deleted else idle + 1})
    # A whole day without jobs: what is left is nothing, or older than a period of inactivity.
    deleted = await jobs.purge_finished(datetime(2000, 1, 1, tzinfo=timezone.utc), end)
    rows = await asyncio.to_thread(SchedulerHistoryStore().prune, cutoff)
    return Step({"background jobs": deleted, "history rows": rows})


TASKS: dict[str, Callable[[JobHistory, dict | None], Awaitable[Step]]] = {
    "expired_plans": expired_plans,
    "run_history": run_history,
}
