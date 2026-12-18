from __future__ import annotations

import pytest

from functions.cost_details_projection_bp import _run, cost_details_projection_step
from tests.functions.test_cost_details_bp import Context, _drive


def progress(phase="reconcile", complete=.4, ready=False, **extra):
    return {"phase": phase, "complete": complete, "label": phase,
            "publishedDataReady": ready, **extra}


def test_continuation_keeps_identity_progress_and_does_not_repeat_planning():
    context = Context()
    calls = []

    def respond(name, request):
        calls.append(name)
        assert request == {"runId": context.instance_id}
        return progress(complete=.5, done=False)

    assert _drive(_run(context), respond) is None
    assert calls.count("cost_details_projection_resolve_plan") == 1
    assert calls.count("cost_details_projection_step") == 64
    resumed = Context(context.continued)
    result = _drive(_run(resumed), lambda name, request: progress(
        "cleanup", .98, True, done=True, status="completed", cleanupPending=False,
    ))
    assert result["progress"]["complete"] == 1
    assert resumed.statuses[-1]["complete"] == 1


@pytest.mark.parametrize("phase,ready,status", [
    ("reconcile", False, "failed"), ("cleanup", True, "partial"),
])
def test_failure_retains_achieved_progress_and_published_readiness(phase, ready, status):
    context = Context({"projection": progress(phase, .75, ready)})
    result = _drive(_run(context), lambda name, request: RuntimeError("Storage unavailable"))
    assert result["status"] == status
    assert result["progress"]["complete"] == .75
    assert result["publishedDataReady"] == ready
    assert result["cleanupFailed"] == (phase == "cleanup")


def test_no_work_does_not_invent_completion_percentage():
    context = Context({"projection": progress()})
    result = _drive(_run(context), lambda name, request: progress(
        "cleanup", .95, True, done=True, status="no_work", cleanupPending=False,
    ))
    assert result["progress"]["complete"] is None


def test_activity_uses_bounded_service_batch(monkeypatch):
    from unittest.mock import Mock

    batch = Mock(return_value={"done": False, "phase": "reconcile", "activitySteps": 16})
    monkeypatch.setattr("functions.cost_details_projection_bp.pipeline.step_batch", batch)
    request = {"runId": "operation"}
    assert cost_details_projection_step(request)["activitySteps"] == 16
    batch.assert_called_once_with(request)
