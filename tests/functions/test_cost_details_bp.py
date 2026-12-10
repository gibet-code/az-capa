from __future__ import annotations

from datetime import datetime, timezone

import pytest

from functions.cost_details_bp import _part, _refresh


class Context:
    current_utc_datetime = datetime(2026, 12, 10, tzinfo=timezone.utc)

    def __init__(self, value=None):
        self.value = value
        self.continued = None

    def get_input(self):
        return self.value

    def call_activity(self, name, request):
        return name, request

    def call_activity_with_retry(self, name, retry, request):
        return name, request

    def call_sub_orchestrator(self, name, request):
        return name, request

    def create_timer(self, due):
        return "timer", due

    def set_custom_status(self, value):
        pass

    def continue_as_new(self, value):
        self.continued = value


def _drive(generator, respond):
    task = next(generator)
    while True:
        try:
            task = generator.send(respond(*task))
        except StopIteration as finished:
            return finished.value


def test_refresh_polls_serially_and_publishes_only_after_all_units_complete():
    plan = {"action": "load", "workUnits": [{"month": "2026-11"}, {"month": "2026-12"}]}
    tasks = []
    polled = False

    def respond(name, request):
        nonlocal polled
        tasks.append(name)
        if name == "cost_details_resolve_plan":
            return plan
        if name == "cost_details_report":
            if not polled:
                polled = True
                return {"status": "pending", "retryAfter": 60}
            return {"status": "ok", "partCount": 1}
        if name == "timer":
            return None
        if name == "cost_details_part_orchestrator":
            return {"status": "completed"}
        if name == "cost_details_complete_unit":
            return {"month": request["unit"]["month"]}
        if name == "cost_details_publish":
            assert request["summaries"] == [{"month": "2026-11"}, {"month": "2026-12"}]
            return {"cleanup": []}
        if name == "cost_details_finish":
            return {"status": "completed"}
        raise AssertionError(name)

    assert _drive(_refresh(Context()), respond) == {"status": "completed"}
    assert tasks.count("timer") == 1
    assert tasks.index("cost_details_publish") > max(
        index for index, name in enumerate(tasks) if name == "cost_details_complete_unit"
    )


def test_report_failure_never_publishes_or_cleans_previous_snapshot():
    tasks = []

    def respond(name, request):
        tasks.append(name)
        if name == "cost_details_resolve_plan":
            return {"action": "load", "workUnits": [{"month": "2026-11"}]}
        return {"status": "error", "error": "permission denied"}

    with pytest.raises(RuntimeError, match="permission denied"):
        _drive(_refresh(Context()), respond)
    assert "cost_details_publish" not in tasks
    assert "cost_details_cleanup" not in tasks


def test_large_parts_continue_as_new_with_bounded_history():
    context = Context({"unit": {"month": "2026-11"}, "part": 0})
    requests = []

    def respond(name, request):
        requests.append(request)
        return {"status": "ok", "offset": request["offset"] + 8, "etag": "stable", "done": False}

    _drive(_part(context), respond)
    assert len(requests) == 128
    assert context.continued["phase"] == "transfer"
    assert context.continued["position"]["offset"] == 1024
    assert context.continued["position"]["etag"] == "stable"


def test_part_converts_only_after_complete_download_and_resumes_conversion():
    context = Context({"unit": {"month": "2026-11"}, "part": 0,
                       "phase": "convert", "position": {"offset": 42, "total": 100, "columns": ["Date"]}})
    tasks = []

    def respond(name, request):
        tasks.append(name)
        assert request["offset"] == 42
        assert request["columns"] == ["Date"]
        assert request["total"] == 100
        return {"offset": 100, "columns": ["Date"], "done": True}

    assert _drive(_part(context), respond) == {"status": "completed"}
    assert tasks == ["cost_details_convert"]
