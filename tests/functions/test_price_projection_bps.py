from __future__ import annotations

from types import SimpleNamespace

from functions import price_sheet_projection_bp, vm_meters_bp
from tests.functions.test_cost_details_bp import Context, _drive


def _run(refresh, answers, value=None):
    calls = []

    def respond(name, request):
        calls.append((name, request))
        return answers[name](request) if name in answers else None

    context = Context(value)
    return _drive(refresh(context), respond), context.statuses, calls


class PoolContext(Context):
    """Sub-orchestrations finish one at a time, in the order chosen by ``pick``."""

    def __init__(self, value, regions, pick):
        super().__init__(value)
        self.regions, self.pick, self.started, self.most = regions, pick, [], 0

    def call_sub_orchestrator(self, name, request):
        assert name == "vm_meters_region_orchestrator" and request["runId"] == self.instance_id
        self.started.append(request["region"])
        return SimpleNamespace(region=request["region"], is_completed=False, result=None)

    def task_any(self, tasks):
        return "any", tasks


def _meters(regions=None, *, limit=2, pick=lambda running: running[0], **answers):
    """``regions``: what each region returns, in the order of the plan."""
    regions = regions or {}
    context = PoolContext({"trigger": "scheduled"}, regions, pick)
    calls = []

    def respond(name, request):
        calls.append((name, request))
        if name == "any":
            if isinstance(request[0], tuple):
                return None
            context.most = max(context.most, len(request))
            task = context.pick(request)
            task.result, task.is_completed = regions[task.region], True
            return None
        return {"vm_meters_resolve_plan": lambda request: {"status": "ok", "maxConcurrency": limit, "regions": list(regions)},
                "vm_meters_cleanup": lambda request: {}, **answers}.get(name, lambda request: None)(request)

    result = _drive(vm_meters_bp._refresh(context), respond)
    return result, context, calls


def _read(sizes=1):
    return {"status": "ok", "sizes": sizes}


def test_vm_meters_fill_a_slot_as_soon_as_a_region_ends():
    regions = {name: _read(500) for name in ("eastus", "westus", "uksouth", "ukwest")}
    # The first region is the slowest.
    result, context, calls = _meters(regions, pick=lambda running: running[-1])
    assert calls[0] == ("vm_meters_resolve_plan", {"trigger": "scheduled"})
    assert (context.started, context.most) == (list(regions), 2)
    assert (result["status"], result["outcomes"]) == ("completed", [{
        "source": "Azure public price list", "status": "completed", "message": "4 of 4 regions, 2,000 VM sizes",
    }])
    assert [(status["complete"], status["label"]) for status in context.statuses] == [
        (0, "Listing Azure regions"), (0, "0 of 4 regions: reading eastus, westus"), (.25, "1 of 4 regions: reading eastus, uksouth"),
        (.5, "2 of 4 regions: reading eastus, ukwest"), (.75, "3 of 4 regions: reading eastus"),
        (.99, "4 of 4 regions: cleaning up"), (1, "Completed"),
    ]


def test_vm_meters_continue_after_a_failed_region():
    result, context, _ = _meters({"eastus": {"status": "error", "error": "Public price list HTTP 400."},
                                  "westus": RuntimeError("secret detail"), "uksouth": _read()})
    assert result["status"] == "partial" and context.started == ["eastus", "westus", "uksouth"]
    assert result["outcomes"][1:] == [
        {"source": "eastus", "status": "failed", "message": "Public price list HTTP 400. The previous data stays in use."},
        {"source": "westus", "status": "failed", "message": "Collection failed. The previous data stays in use."},
    ]


def test_vm_meters_start_no_more_regions_when_azure_stops_answering():
    result, context, calls = _meters({"eastus": {"status": "no_answer"}, "westus": _read(), "uksouth": _read()})
    assert context.started == ["eastus", "westus"]
    assert result["status"] == "partial"
    assert "1 of 3 regions" in result["outcomes"][0]["message"] and "stopped answering" in result["outcomes"][0]["message"]
    assert calls[-1][0] == "vm_meters_cleanup"


def _region(*answers):
    answers = iter(answers)
    calls = []

    def respond(name, request):
        calls.append(name)
        return None if name == "timer" else next(answers)

    return _drive(vm_meters_bp._region(Context({"runId": "r", "region": "eastus"})), respond), calls


def test_a_region_reads_every_page_and_waits_when_asked():
    result, calls = _region({"status": "ok", "done": False, "pages": 1}, {"status": "throttled", "retryAfter": 60},
                            {"status": "ok", "done": True, "sizes": 500})
    assert result == {"status": "ok", "sizes": 500}
    assert calls == ["vm_meters_step", "vm_meters_step", "timer", "vm_meters_step"]


def test_a_region_reports_why_it_ended_without_unexpected_details():
    assert _region({"status": "error", "error": "Public price list HTTP 400."})[0]["error"] == "Public price list HTTP 400."
    assert _region(RuntimeError("secret detail"))[0] == {"status": "error", "error": "Collection failed."}
    assert _region(*[{"status": "throttled", "retryAfter": 30, "noAnswer": True}] * 40)[0] == {"status": "no_answer"}


def test_vm_meters_without_work_or_without_regions():
    assert _meters()[0] == {"status": "no_work"}
    result = _meters(vm_meters_resolve_plan=lambda request: {"status": "error", "error": "No region list."})[0]
    assert (result["status"], result["outcomes"][0]["message"]) == ("failed", "No region list.")


def test_a_refused_region_list_is_asked_again_in_the_same_run():
    refused = {"status": "throttled", "retryAfter": 30}
    plans = iter([refused, {"status": "ok", "maxConcurrency": 5, "regions": ["eastus"]}])
    result, context, calls = _meters({"eastus": _read()}, vm_meters_resolve_plan=lambda request: next(plans))
    assert result["status"] == "completed" and [name for name, _ in calls[:3]] == ["vm_meters_resolve_plan", "timer", "vm_meters_resolve_plan"]
    assert context.statuses[1]["label"] == "Azure is limiting requests, next try in 30 s"
    result, _, _ = _meters(vm_meters_resolve_plan=lambda request: refused)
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
