from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import patch

from services.odcr_history import billing_coverage
from tests.services.test_odcr_plan import metadata, snapshot


def coverage(*snapshots, today=date(2026, 12, 28), **options):
    with patch("core.settings.cost_finalization_lag_days", return_value=2):
        return billing_coverage(metadata(*snapshots, **options), today)


def test_days_collected_before_they_settled_are_not_complete():
    november = snapshot(start=date(2026, 11, 1), end=date(2026, 11, 30))
    december = replace(snapshot(start=date(2026, 12, 1), end=date(2026, 12, 17)),
                       published_at=datetime(2026, 12, 17, 11, 39, tzinfo=timezone.utc))
    window, result = coverage(november, december)
    # Old data moves the window back instead of leaving recent days incomplete.
    assert (window["start"], window["end"]) == ("2026-11-16", "2026-12-15")
    assert result["state"] == "complete" and len(result["completeDates"]) == 30
    # The lag still counts from today for data collected today.
    fresh = replace(december, end=date(2026, 12, 28), published_at=datetime(2026, 12, 28, tzinfo=timezone.utc))
    assert coverage(november, fresh)[0]["end"] == "2026-12-26"


def test_a_source_collected_earlier_leaves_later_days_incomplete():
    late = replace(snapshot("late", start=date(2026, 11, 1), end=date(2026, 12, 17)),
                   published_at=datetime(2026, 12, 19, tzinfo=timezone.utc))
    early = replace(late, source_id="early", published_at=datetime(2026, 12, 17, tzinfo=timezone.utc))
    window, result = coverage(late, early, enabled=("late", "early"))
    assert window["end"] == "2026-12-17"
    assert result["partialDates"] == ["2026-12-16", "2026-12-17"]
