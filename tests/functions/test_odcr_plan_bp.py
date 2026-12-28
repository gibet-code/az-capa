import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.app_scope import ConfiguredAppScope, MODE_ALL, ResolvedAppScope
from functions._authorization import AuthorizationError, require_user
from functions.odcr_plan_bp import odcr_plan
from services.odcr_plan_inventory import load_planning_inventory
from tests.functions.test_odcr_coverage_bp import Dimensions
from tests.services.test_odcr_coverage import vm, V


def request(body=None):
    return SimpleNamespace(
        method="POST", url="http://localhost/api/odcr/plan",
        get_json=lambda: body if body is not None else {},
    )


@pytest.fixture
def endpoint():
    scope = ResolvedAppScope(ConfiguredAppScope(MODE_ALL, (), ("eastus",)), ("sub",))
    with (
        patch("functions.odcr_plan_bp.authorization.require_user") as guard,
        patch("functions.odcr_plan_bp.identity.for_user_action",
              return_value=SimpleNamespace(get_token=lambda: "caller", source="test")) as user,
        patch("functions.odcr_plan_bp.identity.for_backend_operation"),
        patch("functions.odcr_plan_bp.resolve_app_scope", return_value=scope) as resolve,
        patch("functions.odcr_plan_bp.request_dimensions.open_current_view", return_value=Dimensions()),
        patch("services.odcr_plan.load_planning_inventory",
              return_value=([vm()], {"avdVms": 2, "databricksResources": 3})) as inventory,
    ):
        yield guard, user, resolve, inventory


def test_inventory_contract_holds_no_billing_results(endpoint):
    _, _, _, inventory = endpoint
    response = odcr_plan(request())
    assert response.status_code == 200
    body = json.loads(response.get_body())
    assert set(body) == {"count", "value", "metadata"} and body["count"] == 1
    assert body["metadata"]["schemaVersion"] == 2
    assert body["metadata"]["exclusions"] == {"avdVms": 2, "databricksResources": 3}
    assert not {"window", "coverage", "generation"} & set(body["metadata"]) and "period" not in body["value"][0]
    assert inventory.call_args.args == ("caller", ("sub",))
    assert "Server-Timing" in response.headers


@pytest.mark.parametrize("body", [
    [], {"subscriptionIds": [1]}, {"subscriptionIds": [""]}, {"locations": [1]},
    {"contextFilters": [{"fieldKey": "x", "values": []}]},
])
def test_invalid_filters_fail_before_scope_or_history(endpoint, body):
    _, _, resolve, inventory = endpoint
    assert odcr_plan(request(body)).status_code == 400
    resolve.assert_not_called()
    inventory.assert_not_called()


def test_guard_denial_performs_no_protected_work(endpoint):
    guard, user, resolve, inventory = endpoint
    guard.side_effect = AuthorizationError(403, "forbidden", "Denied.")
    assert odcr_plan(request()).status_code == 403
    user.assert_not_called()
    resolve.assert_not_called()
    inventory.assert_not_called()


def test_scope_and_inventory_failures_are_explicit(endpoint):
    _, _, resolve, inventory = endpoint
    resolve.side_effect = RuntimeError("scope failed")
    assert odcr_plan(request()).status_code == 502
    inventory.assert_not_called()
    resolve.side_effect = None
    inventory.side_effect = RuntimeError("query failed")
    response = odcr_plan(request())
    assert response.status_code == 502
    assert json.loads(response.get_body())["error"] == "query_failed"


@pytest.mark.parametrize("body", [
    {"subscriptionIds": []}, {"locations": []}, {"locations": ["westus"]},
])
def test_empty_or_disjoint_scope_never_expands_inventory(endpoint, body):
    _, _, _, inventory = endpoint
    odcr_plan(request(body))
    assert inventory.call_args.args[1] == ()


@pytest.mark.parametrize("role,enabled,status", [
    ("User", True, 200), ("Admin", True, 200), ("None", True, 403),
    ("User", False, 403), ("Admin", False, 403),
])
def test_actual_user_admin_and_feature_policy_precedes_reads(endpoint, role, enabled, status):
    guard, user, _, inventory = endpoint
    guard.side_effect = require_user
    req = request()
    req.headers = {"Cookie": "az_capacity_local_role=" + role}
    with (
        patch("functions._authorization.credentials.is_running_locally", return_value=True),
        patch("functions._authorization.feature_activation.service.is_enabled", return_value=enabled),
    ):
        response = odcr_plan(req)
    assert response.status_code == status
    if status != 200:
        user.assert_not_called()
        inventory.assert_not_called()


def test_real_inventory_uses_caller_visibility(endpoint):
    _, _, _, inventory = endpoint
    inventory.side_effect = load_planning_inventory

    def graph(query, token, *, subscription_ids):
        assert token == "caller" and subscription_ids == ("sub",)
        assert "capacityreservationgroups" not in query
        return [vm()] if "'microsoft.compute/virtualmachines'" in query else []

    with (
        patch("services.odcr_plan_inventory.run_graph_query", side_effect=graph) as query,
        patch("services.compute_skus.pipeline.enrich_vm_rows"),
        patch("services.zone_mapping.pipeline.get_mappings", return_value={}),
    ):
        response = odcr_plan(request({"subscriptionIds": ["sub"], "locations": ["eastus"]}))
    assert response.status_code == 200
    body = json.loads(response.get_body())
    assert [row["id"] for row in body["value"]] == [V]
    assert query.call_count == 5
    assert not any(key.startswith("_") for key in body["value"][0])
