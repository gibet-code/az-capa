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


class JobHistory(Protocol):
    async def purge_finished(self, before: datetime, page: str | None) -> tuple[int, str | None]: ...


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
    """Delete old background jobs page by page, then the rows about them."""
    cursor = cursor or {}
    # Kept for the whole run, because a page only follows the previous one for the same date.
    before = (datetime.fromisoformat(cursor["before"]) if cursor else
              _now() - timedelta(days=settings.data_collection_history_retention_days()))
    deleted, page = await jobs.purge_finished(before, cursor.get("page"))
    if page:
        return Step({"background jobs": deleted}, {"before": before.isoformat(), "page": page})
    rows = await asyncio.to_thread(SchedulerHistoryStore().prune, before)
    return Step({"background jobs": deleted, "history rows": rows})


TASKS: dict[str, Callable[[JobHistory, dict | None], Awaitable[Step]]] = {
    "expired_plans": expired_plans,
    "run_history": run_history,
}
