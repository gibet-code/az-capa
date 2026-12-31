"""Progress of the collectors that download billing reports, so that they all read the same.

Each report counts equally: 10% once Azure prepared it, 45% for its download, 40% for its
conversion, and 5% for checks, publication and cleanup.
"""
from __future__ import annotations

from datetime import datetime

from core.formatting import format_storage_size

READY, CHECKING, PUBLISHING, CLEANING = .10, .95, .96, .98
FAILED_TEXT = "The previous data stays in use."


def report_fraction(downloaded: int, converted: int, total: int) -> float:
    return READY + (.45 * downloaded + .40 * converted) / total


def report_name(source: str, month: str | None = None) -> str:
    return f"{source}, {datetime.strptime(month, '%Y-%m'):%B %Y}" if month else source


def waiting_text(result: dict) -> str:
    if result["status"] == "throttled":
        reason = "no usable answer from Azure" if result.get("noAnswer") else "Azure is limiting requests"
        return f"{reason}, next try in {result['retryAfter']} s"
    return "waiting for Azure to prepare the report"


def transfer_text(action: str, item: str, index: int, count: int, done: int, total: int) -> str:
    """``downloading part 2 of 3, 64 MB of 500 MB``; a single item isn't numbered."""
    numbered = f" {item} {index + 1} of {count}," if count > 1 else ""
    return f"{action}{numbered} {format_storage_size(done)} of {format_storage_size(total)}"


def completion(fractions: list[float], *, completed: bool = False) -> float:
    """Share of the run between 0 and 1. Only a completed run reaches 1."""
    share = round(sum(fractions) / len(fractions), 2) if fractions else 0.0
    return min(1.0 if completed else .99, share)


def set_progress(context, fractions: list[float], name: str | None, phase: str) -> None:
    context.set_custom_status({
        "complete": completion(fractions), "label": f"{name}: {phase}" if name else phase,
    })


def finish_progress(context, fractions: list[float], status: str) -> dict:
    """Last progress of a run, also kept in its result."""
    completed = status == "completed"
    progress = {
        "complete": completion(fractions, completed=completed),
        "label": "Completed" if completed else "Not everything was collected",
    }
    context.set_custom_status(progress)
    return progress
