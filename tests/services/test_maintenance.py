from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from services import maintenance

NOW = datetime(2026, 12, 29, 3, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(days=30)


class Jobs:
    def __init__(self, created):
        self.created = list(created)
        self.calls = []

    async def purge_finished(self, start, end):
        self.calls.append((start, end))
        found = [moment for moment in self.created if start <= moment <= end]
        self.created = [moment for moment in self.created if moment not in found]
        return len(found)


def run(jobs):
    cursor, steps = None, []
    with patch("services.maintenance._now", return_value=NOW), patch(
        "services.maintenance.SchedulerHistoryStore",
    ) as store, patch("core.settings.data_collection_history_retention_days", return_value=30):
        store.return_value.prune.return_value = 7
        while True:
            pruned_before = store.return_value.prune.called
            steps.append(asyncio.run(maintenance.run_history(jobs, cursor)))
            cursor = steps[-1].cursor
            assert not pruned_before
            if cursor is None:
                store.return_value.prune.assert_called_once_with(CUTOFF)
                return steps


def test_old_jobs_are_deleted_by_slices_and_recent_ones_kept():
    recent = CUTOFF + timedelta(minutes=1)
    jobs = Jobs([recent, *(CUTOFF - timedelta(hours=hours) for hours in (1, 7, 8, 40))])
    steps = run(jobs)
    assert jobs.created == [recent]
    assert sum(step.deleted["background jobs"] for step in steps) == 4
    assert steps[-1].deleted["history rows"] == 7
    assert all(end - start == timedelta(hours=6) for start, end in jobs.calls[:-1])
    assert all(end <= CUTOFF for _, end in jobs.calls)


def test_jobs_from_before_a_long_pause_are_not_forgotten():
    jobs = Jobs([CUTOFF - timedelta(days=90)])
    steps = run(jobs)
    assert jobs.created == [] and len(steps) == 5


def test_expired_plans_continue_until_none_is_left():
    with patch("services.maintenance.plan_service") as plans:
        plans.delete_expired.side_effect = [(100, True), (3, False)]
        first = asyncio.run(maintenance.expired_plans(None, None))
        last = asyncio.run(maintenance.expired_plans(None, first.cursor))
    assert first.cursor is not None and last.cursor is None
    assert (first.deleted, last.deleted) == ({"plans": 100}, {"plans": 3})
