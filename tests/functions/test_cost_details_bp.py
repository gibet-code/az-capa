from __future__ import annotations

from datetime import datetime, timezone

import pytest

from functions.cost_details_bp import _flush, _part, _refresh
from functions._report_progress import completion


class Context:
    current_utc_datetime = datetime(2026, 12, 10, tzinfo=timezone.utc)
    instance_id = "synthetic-run"

    def __init__(self, value=None):
        self.value = value
        self.continued = None
        self.statuses = []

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
        self.statuses.append(value)

    def continue_as_new(self, value):
        self.continued = value


def _drive(generator, respond):
    task = next(generator)
    while True:
        try:
            result = respond(*task)
            task = generator.throw(result) if isinstance(result, Exception) else generator.send(result)
        except StopIteration as finished:
            return finished.value


def test_refresh_polls_and_publishes_sources_independently_with_byte_progress():
    plan = {"action": "load", "generation": "run", "workUnits": [
        {"sourceId": source, "source": {"displayName": "Synthetic"}, "month": "2026-11", "prefix": f"prefix/{source}/"} for source in ("one", "two")
    ]}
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
            return {"status": "ok", "partCount": 1, "partBytes": [100]}
        if name == "timer":
            assert "cost_details_complete_unit" not in tasks
            assert "cost_details_publish" not in tasks
            return None
        if name == "cost_details_part_orchestrator":
            return {"done": True, "phase": "convert", "position": {"offset": 100},
                    "downloaded": 100, "converted": 100}
        if name == "cost_details_complete_unit":
            return {"done": True, "summary": {"sourceId": request["unit"]["sourceId"], "rows": 1234}}
        if name == "cost_details_publish":
            assert len(request["summaries"]) == 1
            return {"published": True}
        if name == "cost_details_cleanup":
            return {"done": True}
        if name == "cost_details_expire_staging":
            return {"cursor": None}
        if name == "cost_details_finish":
            return {"status": "completed", "cleanupPending": False, "moreCleanup": False}
        raise AssertionError(name)

    context = Context()
    result = _drive(_refresh(context), respond)
    assert result["status"] == "completed"
    assert tasks.count("timer") == 1
    assert tasks.count("cost_details_publish") == 2
    assert tasks.index("cost_details_publish") < max(index for index, name in enumerate(tasks) if name == "cost_details_report")
    assert all(value["complete"] < 1 for value in context.statuses[:-1])
    assert context.statuses[-1] == {"complete": 1, "label": "Completed"}
    assert [(item["source"], item["month"], item["message"]) for item in result["outcomes"]] == [
        ("Synthetic", "2026-11", "1,234 rows")] * 2


def test_report_failure_never_publishes_or_cleans_previous_snapshot():
    tasks = []

    def respond(name, request):
        tasks.append(name)
        if name == "cost_details_resolve_plan":
            return {"action": "load", "generation": "run", "workUnits": [
                {"sourceId": "one", "source": {"displayName": "Synthetic"}, "month": "2026-11"}]}
        if name == "cost_details_expire_staging":
            return {"cursor": None}
        if name == "cost_details_finish":
            return {"cleanupPending": False, "moreCleanup": False}
        return {"status": "error", "error": "Cost Details HTTP 403."}

    result = _drive(_refresh(Context()), respond)
    assert result["status"] == "failed"
    assert result["outcomes"][0]["message"].startswith("Cost Details HTTP 403.")
    assert "cost_details_publish" not in tasks
    assert "cost_details_cleanup" not in tasks


def test_unverified_empty_report_failure_does_not_block_other_source_publication():
    published = []

    def respond(name, request):
        if name == "cost_details_resolve_plan":
            return {"generation": "run", "workUnits": [
                {"sourceId": source, "source": {"displayName": "Synthetic"}, "month": "2026-11", "prefix": f"{source}/"}
                for source in ("unverified", "verified-empty")
            ]}
        if name == "cost_details_report":
            if request["unit"]["sourceId"] == "unverified":
                return ValueError("Cost Details HTTP 204 has no verifiable report manifest.")
            return {"status": "ok", "partCount": 0, "partBytes": []}
        if name == "cost_details_complete_unit":
            return {"done": True, "summary": {"sourceId": request["unit"]["sourceId"], "rows": 1234}}
        if name == "cost_details_publish":
            published.extend(request["summaries"])
            return {"published": True}
        return {
            "cost_details_cleanup": {"done": True},
            "cost_details_expire_staging": {"cursor": None},
            "cost_details_finish": {"cleanupPending": False, "moreCleanup": False},
        }[name]

    context = Context()
    result = _drive(_refresh(context), respond)
    assert result["status"] == "partial"
    assert published == [{"sourceId": "verified-empty", "rows": 1234}]
    assert [(item["sourceId"], item["status"]) for item in result["outcomes"]] == [
        ("unverified", "failed"), ("verified-empty", "completed"),
    ]
    assert "204" not in result["outcomes"][0]["message"], "only messages known to be safe are shown"
    assert result["progress"]["complete"] == .5


def test_part_reports_a_refused_download_with_its_reason():
    context = Context({"unit": {"month": "2026-11"}, "part": 0, "phase": "transfer", "position": {"offset": 0}})
    refused = {"status": "error", "error": "Cost Details HTTP 403."}
    assert _drive(_part(context), lambda name, request: refused) == {"error": "Cost Details HTTP 403."}


def test_download_without_an_answer_waits_and_says_why():
    unit = {"sourceId": "one", "source": {"displayName": "Synthetic"}, "month": "2026-11", "prefix": "p/"}
    context, waited = Context(), []

    def respond(name, request):
        if name == "cost_details_resolve_plan":
            return {"generation": "run", "workUnits": [unit]}
        if name == "cost_details_report":
            return {"status": "ok", "partCount": 1, "partBytes": [100]}
        if name == "timer":
            waited.append(context.statuses[-1])
            return None
        assert not waited, "enough"
        return _drive(_part(Context(request)), lambda name, request: {"status": "throttled", "retryAfter": 30, "noAnswer": True})

    with pytest.raises(AssertionError, match="enough"):
        _drive(_refresh(context), respond)
    assert waited == [{"complete": .1, "label": "Synthetic, November 2026: no usable answer from Azure, next try in 30 s"}]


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

    assert _drive(_part(context), respond)["done"]
    assert tasks == ["cost_details_convert"]


def test_failed_job_fraction_is_retained_and_never_reported_as_success():
    assert completion([.325, 1, 0]) == .44
    assert completion([1, 1]) == .99
    assert completion([1, 1], completed=True) == 1
    assert completion([]) == 0


def test_parent_continuation_preserves_fixed_denominator_and_byte_checkpoints():
    plan = {"generation": "run", "workUnits": [{"sourceId": "one", "source": {"displayName": "Synthetic"}, "month": "2026-11"}]}
    context = Context()

    def respond(name, request):
        if name == "cost_details_resolve_plan":
            return plan
        if name == "cost_details_report":
            return {"partCount": 1, "partBytes": [1000], "status": "ok"}
        if name == "cost_details_part_orchestrator":
            offset = request["position"]["offset"] + 1
            return {"done": False, "phase": "transfer", "position": {"offset": offset},
                    "downloaded": offset, "converted": 0}
        raise AssertionError(name)

    assert _drive(_refresh(context), respond) is None
    state = context.continued["acquisition"]
    assert state["position"]["offset"] == 64
    assert state["fractions"] == [.1 + .45 * 64 / 1000]
    assert state["index"] == 0


def test_zero_part_report_has_no_divide_by_zero_and_cleanup_pending_caps_completion():
    context = Context()

    def respond(name, request):
        return {
            "cost_details_resolve_plan": {"generation": "run", "workUnits": [
                {"sourceId": "one", "source": {"displayName": "Synthetic"}, "month": "2026-11", "prefix": "p/"}]},
            "cost_details_report": {"status": "ok", "partCount": 0, "partBytes": []},
            "cost_details_complete_unit": {"done": True, "summary": {"rows": 0}},
            "cost_details_publish": {"published": True},
            "cost_details_cleanup": {"done": True},
            "cost_details_expire_staging": {"cursor": None},
            "cost_details_finish": {"cleanupPending": True, "moreCleanup": False},
        }[name]

    result = _drive(_refresh(context), respond)
    assert result["status"] == "partial"
    assert context.statuses[-1]["complete"] == .99


def test_partial_failure_retains_first_job_progress_while_next_source_publishes():
    context = Context()
    chunks = 0
    published = []

    def respond(name, request):
        nonlocal chunks
        if name == "cost_details_resolve_plan":
            return {"generation": "run", "workUnits": [
                {"sourceId": source, "source": {"displayName": "Synthetic"}, "month": "2026-11", "prefix": f"{source}/"} for source in ("one", "two")
            ]}
        if name == "cost_details_report":
            return {"status": "ok", "partCount": 1, "partBytes": [100]}
        if name == "cost_details_part_orchestrator":
            chunks += 1
            if chunks == 2:
                return RuntimeError("Synthetic failure")
            done = chunks > 2
            return {"done": done, "phase": "convert" if done else "transfer", "position": {"offset": 50},
                    "downloaded": 100 if done else 50, "converted": 100 if done else 0}
        if name == "cost_details_complete_unit":
            return {"done": True, "summary": {"sourceId": request["unit"]["sourceId"], "rows": 1234}}
        if name == "cost_details_publish":
            published.extend(request["summaries"])
            return {"published": True}
        return {
            "cost_details_cleanup": {"done": True},
            "cost_details_expire_staging": {"cursor": None},
            "cost_details_finish": {"cleanupPending": False, "moreCleanup": False},
        }[name]

    result = _drive(_refresh(context), respond)
    assert result["status"] == "partial"
    assert published == [{"sourceId": "two", "rows": 1234}]
    assert context.statuses[-1]["complete"] == .66
    assert result["progress"]["complete"] == .66


def test_cleanup_continuation_does_not_repeat_publication_or_lose_ready_state():
    unit = {"sourceId": "one", "source": {"displayName": "Synthetic"}, "month": "2026-11", "prefix": "p/"}
    state = {"plan": {"generation": "run", "workUnits": [unit]}, "index": 1, "fractions": [.98], "outcomes": [],
             "stage": "cleanup", "pending": [{"index": 0, "summary": {"rows": 0}}]}
    context = Context({"acquisition": state})
    calls = []

    def respond(name, request):
        calls.append(name)
        assert name == "cost_details_cleanup"
        return {"done": False}

    assert _drive(_refresh(context), respond) is None
    assert len(calls) == 64
    assert context.continued["acquisition"]["stage"] == "cleanup"
    assert context.continued["acquisition"]["fractions"] == [.98]


def test_run_cleanup_failure_preserves_published_ready_and_final_progress():
    state = {"plan": {"generation": "run", "workUnits": [{}]}, "index": 1, "fractions": [1], "outcomes": [
        {"sourceId": "one", "month": "2026-11", "status": "completed"}]}
    context = Context({"acquisition": state})
    result = _drive(_refresh(context), lambda name, request: RuntimeError("Synthetic cleanup failure"))
    assert result["status"] == "partial"
    assert result["cleanupFailed"] and result["cleanupPending"]
    assert result["progress"]["complete"] == .99
    assert result["outcomes"][0]["status"] == "completed"


def test_flush_continuation_retains_target_and_cursor_without_closing_operation():
    context = Context({"operationInput": {"sourceId": "one"}})
    calls = []

    def respond(name, request):
        calls.append(dict(request))
        return {"done": False, "cursor": {"phase": "runs", "token": str(len(calls))}}

    assert _drive(_flush(context), respond) is None
    assert len(calls) == 64
    assert context.continued["operationInput"] == {"sourceId": "one"}
    assert context.continued["flushCursor"]["token"] == "64"


@pytest.mark.parametrize("fail_month", [None, "2026-11"])
def test_source_months_publish_in_one_atomic_batch_or_previous_source_is_retained(fail_month):
    units = [{"sourceId": source, "source": {"displayName": "Synthetic"}, "month": month, "prefix": f"{source}/{month}/"}
             for source, month in [("one", "2026-10"), ("one", "2026-11"), ("two", "2026-11")]]
    publications = []
    context = Context()

    def respond(name, request):
        if name == "cost_details_resolve_plan":
            return {"generation": "run", "workUnits": units}
        if name == "cost_details_report":
            unit = request["unit"]
            if unit["sourceId"] == "one" and unit["month"] == fail_month:
                return {"status": "error", "error": "Synthetic report failure"}
            return {"status": "ok", "partCount": 0, "partBytes": []}
        if name == "cost_details_complete_unit":
            return {"done": True, "summary": {"sourceId": request["unit"]["sourceId"], "month": request["unit"]["month"], "rows": 0}}
        if name == "cost_details_publish":
            publications.append(request["summaries"])
            return {"published": True}
        return {
            "cost_details_cleanup": {"done": True},
            "cost_details_expire_staging": {"cursor": None},
            "cost_details_finish": {"cleanupPending": False, "moreCleanup": False},
        }[name]

    result = _drive(_refresh(context), respond)
    if fail_month:
        assert publications == [[{"sourceId": "two", "month": "2026-11", "rows": 0}]]
        assert result["status"] == "partial"
        assert sum(item["status"] == "failed" for item in result["outcomes"]) == 2
    else:
        assert publications[0] == [{"sourceId": "one", "month": "2026-10", "rows": 0}, {"sourceId": "one", "month": "2026-11", "rows": 0}]
        assert len(publications) == 2
        assert result["status"] == "completed"
