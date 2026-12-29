from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from services import maintenance

NOW = datetime(2026, 12, 29, 3, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(days=30)


class Jobs:
    """Pages of deleted jobs; an empty page can be followed by others."""

    def __init__(self, *pages):
        self.pages = pages
        self.calls = []

    async def purge_finished(self, before, page):
        self.calls.append((before, page))
        index = int(page or 0)
        return self.pages[index], str(index + 1) if index + 1 < len(self.pages) else None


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


def test_old_jobs_are_deleted_page_by_page_even_after_an_empty_page():
    jobs = Jobs(100, 0, 4)
    steps = run(jobs)
    assert jobs.calls == [(CUTOFF, None), (CUTOFF, "1"), (CUTOFF, "2")]
    assert sum(step.deleted["background jobs"] for step in steps) == 104
    assert steps[-1].deleted["history rows"] == 7


def test_expired_plans_continue_until_none_is_left():
    with patch("services.maintenance.plan_service") as plans:
        plans.delete_expired.side_effect = [(100, True), (3, False)]
        first = asyncio.run(maintenance.expired_plans(None, None))
        last = asyncio.run(maintenance.expired_plans(None, first.cursor))
    assert first.cursor is not None and last.cursor is None
    assert (first.deleted, last.deleted) == ({"plans": 100}, {"plans": 3})
