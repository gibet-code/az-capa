from __future__ import annotations

from functions import price_sheet_projection_bp, vm_meters_bp
from tests.functions.test_cost_details_bp import Context, _drive


def _run(refresh, answers, value=None):
    """Follow a run across its continuations, as Durable does."""
    statuses, calls = [], []

    def respond(name, request):
        calls.append((name, request))
        return answers[name](request) if name in answers else None

    while True:
        context = Context(value)
        result = _drive(refresh(context), respond)
        statuses += context.statuses
        if context.continued is None:
            return result, statuses, calls
        value = context.continued


def _meters(step, **answers):
    return _run(vm_meters_bp._refresh, {
        "vm_meters_resolve_plan": lambda request: {"status": "ok", "regions": ["eastus", "westus", "uksouth"]},
        "vm_meters_step": step, "vm_meters_cleanup": lambda request: {}, **answers,
    }, {"trigger": "scheduled"})


def test_vm_meters_read_every_page_of_every_region_and_wait_when_asked():
    pages = iter([{"status": "ok", "done": False, "pages": 1}, {"status": "throttled", "retryAfter": 60}])
    result, statuses, calls = _meters(lambda request: next(pages, {"status": "ok", "done": True, "sizes": 500}))
    assert calls[0] == ("vm_meters_resolve_plan", {"trigger": "scheduled"})
    assert (result["status"], result["outcomes"]) == ("completed", [{
        "source": "Azure public price list", "status": "completed", "message": "3 of 3 regions, 1,500 VM sizes",
    }])
    labels = [status["label"] for status in statuses]
    assert labels[:5] == ["Listing Azure regions", "eastus: reading page 1", "eastus: reading page 2",
                          "eastus: Azure is limiting requests, next try in 60 s", "eastus: reading page 2"]
    progress = [status["complete"] for status in statuses]
    assert progress == sorted(progress) and progress[-1] == 1


def test_vm_meters_continue_after_a_failed_region():
    def step(request):
        return RuntimeError("secret detail") if request["region"] == "westus" else {"status": "ok", "done": True, "sizes": 1}

    result, _, calls = _meters(step)
    assert result["status"] == "partial"
    assert result["outcomes"][1] == {
        "source": "westus", "status": "failed", "message": "Collection failed. The previous data stays in use.",
    }
    assert [request["region"] for name, request in calls if name == "vm_meters_step"] == ["eastus", "westus", "uksouth"]


def test_vm_meters_stop_when_azure_no_longer_answers():
    def step(request):
        if request["region"] == "eastus":
            return {"status": "ok", "done": True, "sizes": 1}
        return {"status": "throttled", "retryAfter": 30, "noAnswer": True}

    result, _, calls = _meters(step)
    assert result["status"] == "partial"
    assert "1 of 3 regions" in result["outcomes"][0]["message"] and "stopped answering" in result["outcomes"][0]["message"]
    assert {request["region"] for name, request in calls if name == "vm_meters_step"} == {"eastus", "westus"}
    assert calls[-1][0] == "vm_meters_cleanup"


def test_vm_meters_without_work_or_without_regions():
    assert _meters(None, vm_meters_resolve_plan=lambda request: {"status": "ok", "regions": []})[0] == {"status": "no_work"}
    result = _meters(None, vm_meters_resolve_plan=lambda request: {"status": "error", "error": "No region list."})[0]
    assert (result["status"], result["outcomes"][0]["message"]) == ("failed", "No region list.")


def test_a_refused_region_list_is_asked_again_in_the_same_run():
    refused = {"status": "throttled", "retryAfter": 30}
    plans = iter([refused, {"status": "ok", "regions": ["eastus"]}])
    read = lambda request: {"status": "ok", "done": True, "sizes": 1}
    result, statuses, calls = _meters(read, vm_meters_resolve_plan=lambda request: next(plans))
    assert result["status"] == "completed" and [name for name, _ in calls[:3]] == ["vm_meters_resolve_plan", "timer", "vm_meters_resolve_plan"]
    assert statuses[1]["label"] == "Azure is limiting requests, next try in 30 s"
    result, _, _ = _meters(read, vm_meters_resolve_plan=lambda request: refused)
    assert (result["status"], result["outcomes"][0]["message"]) == ("failed", "Azure did not return the list of regions.")


def test_projection_continues_after_a_failed_source_and_has_no_work_without_changes():
    units = [{"sourceId": name, "name": name.title(), "month": "2026-12", "runId": "r"} for name in ("one", "two")]
    answers = {
        "price_sheet_projection_resolve_plan": lambda request: {"units": units},
        "price_sheet_projection_build": lambda unit: RuntimeError("detail") if unit["sourceId"] == "one"
        else {"month": "2026-12", "meters": 1234},
    }
    result, statuses, calls = _run(price_sheet_projection_bp._refresh, answers)
    assert result["status"] == "partial"
    assert [(item["source"], item["message"]) for item in result["outcomes"]] == [
        ("One", "Projection failed. The previous data stays in use."), ("Two", "1,234 VM meters"),
    ]
    assert statuses[0]["label"] == "One, December 2026: reading VM prices"
    assert calls[-1][0] == "price_sheet_projection_cleanup"
    answers["price_sheet_projection_resolve_plan"] = lambda request: {"units": []}
    assert _run(price_sheet_projection_bp._refresh, answers)[0] == {"status": "no_work"}
