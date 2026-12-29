from __future__ import annotations

from types import SimpleNamespace

import pytest

from functions.maintenance_bp import _run


class Context:
    def __init__(self):
        self.statuses, self.continued = [], None

    def call_activity_with_retry(self, name, _retry, request):
        assert name == "maintenance_step"
        return request

    def set_custom_status(self, value):
        self.statuses.append(value)

    def continue_as_new(self, value):
        self.continued = value


def drive(incoming, answer):
    context = Context()
    generator = _run(context, incoming)
    request = next(generator)
    while True:
        try:
            request = generator.send(answer(request))
        except StopIteration as finished:
            return SimpleNamespace(result=finished.value, context=context)


@pytest.mark.parametrize("counts,status,message", [
    ([{"plans": 0}], "no_work", "Nothing to delete"),
    ([{"plans": 1}], "completed", "Deleted 1 plan"),
    ([{"background jobs": 1000}, {"background jobs": 234, "history rows": 1}], "completed",
     "Deleted 1,234 background jobs and 1 history row"),
])
def test_steps_are_added_up_and_explained(counts, status, message):
    steps = iter(counts)
    seen = []

    def answer(request):
        seen.append(request)
        deleted = next(steps)
        return {"deleted": deleted, "cursor": None if len(seen) == len(counts) else {"step": len(seen)}}

    run = drive({"task": "any"}, answer)
    assert (run.result["status"], run.result["message"]) == (status, message)
    assert [request["cursor"] for request in seen] == [None, {"step": 1}][:len(counts)]


def test_a_long_task_continues_with_its_position_and_counts():
    run = drive({"task": "any"}, lambda _: {"deleted": {"plans": 2}, "cursor": {"next": True}})
    assert run.result is None
    assert run.context.continued == {"task": "any", "cursor": {"next": True}, "deleted": {"plans": 128}}
