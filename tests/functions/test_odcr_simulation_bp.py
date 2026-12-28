from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.app_scope import AppScopeInitializingError
from core.identity import UserAuditMetadata, UserNotAuthenticated
from functions import odcr_simulation_bp as bp
from functions._authorization import AuthorizationError
from services.data_collection.dispatcher import RunStatus
from services.odcr_simulation_runs import Owner, SimulationError

A = "/subscriptions/s/resourcegroups/rg/providers/microsoft.compute/virtualmachines/a"
ID = "a" * 32


def request(method="GET", body=None, **params):
    return SimpleNamespace(method=method, route_params={"simulationId": ID}, params=params, get_json=lambda: body)


def handler(name):
    # Durable client bindings wrap the function; tests supply the client themselves.
    function = getattr(bp, name)
    function = getattr(getattr(function, "_function", None), "_func", function)
    return getattr(function, "client_function", function)


@pytest.fixture
def app():
    client = SimpleNamespace(start_new=AsyncMock(return_value=ID), terminate=AsyncMock(), get_status=AsyncMock())
    with (
        patch.object(bp.authorization, "require_user") as guard,
        patch.object(bp.identity, "for_user_action", return_value=SimpleNamespace(get_token=lambda: "user-token")) as user,
        patch.object(bp.identity, "user_audit_metadata", return_value=UserAuditMetadata("t", "o", "Name")),
        patch.object(bp.identity, "for_backend_operation"), patch.object(bp, "resolve_app_scope", return_value="scope") as scope,
        patch.object(bp, "service") as service,
    ):
        service.create.return_value = ID
        yield SimpleNamespace(client=client, guard=guard, user=user, scope=scope, service=service)


def call(name, req, *args):
    response = asyncio.run(handler(name)(req, *args))
    return response.status_code, json.loads(response.get_body() or b"null"), response.headers


def test_start_checks_access_as_the_user_then_queues_only_the_id(app):
    status, body, headers = call("odcr_simulation_start", request("POST", {"resourceIds": [A]}), app.client)
    assert (status, body) == (202, {"simulationId": ID, "status": "running"})
    assert headers["Location"] == f"/api/odcr/simulations/{ID}" and headers["Retry-After"] == "1"
    app.service.create.assert_called_once_with("user-token", Owner("t", "o"), (A,), "scope")
    app.client.start_new.assert_awaited_once_with("odcr_simulation_orchestrator", instance_id=ID)


def test_a_failed_launch_leaves_nothing_behind(app):
    app.client.start_new.side_effect = RuntimeError("queue down")
    status, body, _ = call("odcr_simulation_start", request("POST", {"resourceIds": [A]}), app.client)
    assert status == 502 and body["error"] == "simulation_failed"
    app.service.discard.assert_called_once_with(ID)


def test_errors_use_the_shared_shape(app):
    assert call("odcr_simulation_start", request("POST", {}), app.client)[0] == 400
    app.service.create.side_effect = SimulationError("resource_not_accessible", "No.", 403, resourceIds=[A])
    status, body, _ = call("odcr_simulation_start", request("POST", {"resourceIds": [A]}), app.client)
    assert (status, body) == (403, {"error": "resource_not_accessible", "message": "No.", "resourceIds": [A]})
    app.scope.side_effect = AppScopeInitializingError("warming")
    assert call("odcr_simulation_start", request("POST", {"resourceIds": [A]}), app.client)[0] == 503
    app.client.start_new.assert_not_awaited()


@pytest.mark.parametrize("name,args", [
    ("odcr_simulation_start", 1), ("odcr_simulation", 1), ("odcr_simulation_shopping_list", 0),
    ("odcr_simulation_running_count", 0),
])
def test_every_route_requires_the_user_policy_and_a_signed_in_user(app, name, args):
    app.user.side_effect = UserNotAuthenticated()
    assert call(name, request("POST"), *[app.client] * args)[0] == 401
    app.guard.side_effect = AuthorizationError(403, "forbidden", "Denied.")
    assert call(name, request("POST"), *[app.client] * args)[0] == 403
    assert app.guard.call_args.kwargs == {"feature": "odcr"}
    assert app.service.mock_calls == []


@pytest.mark.parametrize("runtime,stopped", [("Running", False), ("Pending", False), ("Failed", True), (None, False)])
def test_status_detects_a_job_that_stopped_without_a_result(app, runtime, stopped):
    app.service.status.return_value = {"simulationId": ID, "status": "running"}
    job = RunStatus(runtime_status=runtime, custom_status=None, output=None) if runtime else None
    with patch.object(bp, "DurableClientAdapter") as adapter:
        adapter.return_value.get_status = AsyncMock(return_value=job)
        assert call("odcr_simulation", request(), app.client)[0] == 200
    assert app.service.mark_stopped.called is stopped
    app.service.status.assert_called_with(ID, Owner("t", "o"))


def test_delete_discards_the_data_even_if_the_job_cannot_be_stopped(app):
    app.service.status.return_value = {"status": "running"}
    app.client.terminate.side_effect = RuntimeError("gone")
    assert call("odcr_simulation", request("DELETE"), app.client)[0] == 204
    app.service.discard.assert_called_once_with(ID, Owner("t", "o"))
    app.client.terminate.reset_mock()
    app.service.status.return_value = {"status": "ready"}
    assert call("odcr_simulation", request("DELETE"), app.client)[0] == 204
    app.client.terminate.assert_not_awaited()


def test_results_pass_the_owner_and_options(app):
    app.service.shopping_list.return_value = {"lines": []}
    app.service.running_count.return_value = {"average": []}
    assert call("odcr_simulation_shopping_list", request())[1] == {"lines": []}
    app.service.shopping_list.assert_called_once_with(ID, Owner("t", "o"), "all")
    assert call("odcr_simulation_running_count", request(sharing="none", lineId="x"))[0] == 200
    app.service.running_count.assert_called_once_with(ID, Owner("t", "o"), "none", "x")
