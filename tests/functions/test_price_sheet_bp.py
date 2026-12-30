from __future__ import annotations

import pytest

from functions.price_sheet_bp import _flush, _refresh
from tests.functions.test_cost_details_bp import Context, _drive

UNITS = [{"source": {"sourceId": name, "displayName": name.title()}} for name in ("one", "two")]


def _answers(**overrides):
    answers = {
        "price_sheet_resolve_plan": lambda request: {"units": UNITS},
        "price_sheet_report": lambda request: {"status": "ok", "month": "2026-12", "bytes": 100},
        "price_sheet_transfer": lambda request: {"status": "ok", "offset": 100, "etag": "e", "done": True},
        "price_sheet_inspect": lambda request: {"files": 2},
        "price_sheet_convert": lambda request: {"rows": 10},
        "price_sheet_publish": lambda request: {"rows": 1234, "month": "2026-11"},
        "price_sheet_sweep": lambda request: {"done": True, "cursor": None},
        "timer": lambda request: None,
        **overrides,
    }
    calls = []

    def respond(name, request):
        calls.append((name, request))
        return answers[name](request)

    return respond, calls


def _run(respond, value=None):
    """Follow a run across its continuations, as Durable does."""
    statuses = []
    while True:
        context = Context(value)
        result = _drive(_refresh(context), respond)
        statuses += context.statuses
        if context.continued is None:
            return result, statuses
        value = context.continued


def test_each_source_is_published_alone_and_progress_never_goes_back():
    respond, calls = _answers()
    result, statuses = _run(respond, {"trigger": "scheduled"})
    assert calls[0] == ("price_sheet_resolve_plan", {"runId": "synthetic-run", "trigger": "scheduled"})
    assert result["status"] == "completed"
    assert [(item["source"], item["month"], item["message"]) for item in result["outcomes"]] == [
        ("One", "2026-11", "1,234 rows"), ("Two", "2026-11", "1,234 rows"),
    ]
    assert [name for name, _ in calls].count("price_sheet_convert") == 4
    progress = [status["complete"] for status in statuses]
    assert progress == sorted(progress) and progress[-1] < 1


def test_a_failed_source_does_not_stop_the_others_and_hides_the_signed_url():
    def report(request):
        if request["unit"] is UNITS[0]:
            return RuntimeError("https://x.blob.core.windows.net/?sig=secret")
        return {"status": "ok", "month": "2026-12", "bytes": 100}

    respond, _ = _answers(price_sheet_report=report)
    result, _ = _run(respond)
    assert [item["status"] for item in result["outcomes"]] == ["failed", "completed"]
    assert result["status"] == "partial"
    assert "secret" not in str(result) and "previous price sheet stays in use" in str(result)
    respond, _ = _answers(price_sheet_report=lambda request: {"status": "error", "error": "Price sheet HTTP 403."})
    result, _ = _run(respond)
    assert result["status"] == "failed"
    assert "HTTP 403" in result["outcomes"][0]["message"]


@pytest.mark.parametrize("overrides", [
    {"price_sheet_resolve_plan": lambda request: {"units": []}},
    {"price_sheet_report": lambda request: {"status": "unchanged", "month": "2026-12"}},
])
def test_nothing_to_collect_is_no_work(overrides):
    respond, calls = _answers(**overrides)
    assert _run(respond)[0] == {"status": "no_work"}
    assert calls[-1][0] == "price_sheet_sweep"


def test_throttled_transfer_waits_then_continues_from_the_same_position():
    results = iter([{"status": "ok", "offset": 50, "etag": "e", "done": False}, {"status": "throttled", "retryAfter": 30},
                    {"status": "ok", "offset": 100, "etag": "e", "done": True}])
    respond, calls = _answers(price_sheet_transfer=lambda request: next(results),
                              price_sheet_resolve_plan=lambda request: {"units": UNITS[:1]})
    assert _run(respond)[0]["status"] == "completed"
    assert [request["offset"] for name, request in calls if name == "price_sheet_transfer"] == [0, 50, 50]
    assert sum(name == "timer" for name, _ in calls) == 1


def test_failed_cleanup_is_reported_without_hiding_the_published_sheets():
    respond, _ = _answers(price_sheet_sweep=lambda request: RuntimeError("storage"))
    result, _ = _run(respond)
    assert (result["status"], result["cleanupFailed"]) == ("partial", True)


def test_flush_passes_its_targets_to_every_step():
    pages = iter([{"done": False, "cursor": "next"}, {"done": True, "cursor": None}])
    calls = []
    result = _drive(_flush(Context({"operationInput": {"targets": ["one"]}})),
                    lambda name, request: calls.append(request) or next(pages))
    assert result == {"status": "completed"}
    assert calls == [{"targets": ["one"], "runId": "synthetic-run", "cursor": None},
                     {"targets": ["one"], "runId": "synthetic-run", "cursor": "next"}]
