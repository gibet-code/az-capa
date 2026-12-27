from copy import deepcopy
from unittest.mock import patch

import pytest

from services.odcr_plan_inventory import load_planning_inventory
from tests.functions.test_odcr_coverage_bp import Dimensions
from tests.services.test_odcr_coverage import VM, VMSS, POOL, V, M, vm, model
from tests.services.test_odcr_resource_inventory import pool

GUID = "00000000-0000-0000-0000-000000000001"


def load(vms=(), models=(), pools=(), hosts=(), workspaces=(), locations=()):
    def graph(query, token, *, subscription_ids):
        assert token == "caller"
        assert subscription_ids == ("sub",)
        if query.startswith("DesktopVirtualizationResources"):
            return deepcopy(hosts)
        if "'microsoft.databricks/workspaces'" in query:
            return deepcopy(workspaces)
        if "'microsoft.compute/virtualmachines'" in query:
            return deepcopy(vms)
        if "'microsoft.compute/virtualmachinescalesets'" in query:
            return deepcopy(models)
        if "'microsoft.containerservice/managedclusters'" in query:
            return deepcopy(pools)
        raise AssertionError(query)
    with (
        patch("services.odcr_plan_inventory.run_graph_query", side_effect=graph) as query,
        patch("services.compute_skus.pipeline.enrich_vm_rows"),
        patch("services.zone_mapping.pipeline.get_mappings", return_value={}),
    ):
        result = load_planning_inventory("caller", ("sub",), locations=locations, dimensions=Dimensions())
        assert query.call_count == 5
        return result


def test_population_keeps_flexible_zero_scale_unknown_and_suppresses_aks_backing():
    rows, counts, _ = load(
        [vm(), vm(V + "-flex", configuration={"virtualMachineScaleSet": {"id": M + "-flex"}},
                  isVmssFlexible=True),
         vm(V + "-node", configuration={"virtualMachineScaleSet": {"id": M + "-aks"}})],
        [model(count=0), model(M + "-aks", poolName="system")], [pool()],
    )
    assert len(rows) == 4
    assert {row["resourceType"] for row in rows} == {VM, VMSS, POOL}
    assert next(row for row in rows if row["id"] == V + "-flex")["typeDetails"]["parentId"] == M + "-flex"
    assert counts == {"avdVms": 0, "databricksResources": 0}
    assert all("protection" not in row and "odcrCoverage" not in row for row in rows)


@pytest.mark.parametrize("registration,excluded", [(GUID, True), (GUID[:-1] + "2", False), (None, False)])
def test_avd_requires_matching_current_incarnation(registration, excluded):
    rows, counts, caveats = load(
        [vm(configuration={"vmId": GUID})],
        hosts=[{"resourceId": V.upper(), "virtualMachineId": registration}],
    )
    assert counts["avdVms"] == int(excluded)
    assert len(rows) == int(not excluded)
    if not excluded:
        assert any("AVD" in reason for reason in caveats[V])


def test_databricks_exact_link_not_managed_name_and_counts_follow_location():
    rows, counts, _ = load(
        [vm(), vm(V.replace("/rg/", "/looks-managed/"))],
        workspaces=[{"managedResourceGroupId": "/subscriptions/sub/resourceGroups/rg"}],
    )
    assert len(rows) == 1
    assert counts["databricksResources"] == 1
    rows, counts, _ = load(
        [vm()], workspaces=[{"managedResourceGroupId": "/subscriptions/sub/resourceGroups/rg"}],
        locations=["westus"],
    )
    assert rows == []
    assert counts["databricksResources"] == 0


def test_ambiguous_ownership_stays_on_pools_not_standalone_models():
    rows, _, caveats = load(
        models=[model(poolName="system")], pools=[pool(), pool(id=pool()["id"] + "-other")],
    )
    assert len(rows) == 2 and all(row["resourceType"] == POOL for row in rows)
    assert all(any("ambiguous" in reason for reason in reasons) for reasons in caveats.values())


def test_inventory_failure_is_not_an_empty_report():
    with patch("services.odcr_plan_inventory.run_graph_query", side_effect=RuntimeError("query failed")):
        with pytest.raises(RuntimeError, match="query failed"):
            load_planning_inventory("caller", ("sub",), locations=(), dimensions=Dimensions())


def test_conflicting_current_incarnations_do_not_confirm_avd_exclusion():
    rows, counts, caveats = load(
        [vm(configuration={"vmId": GUID}), vm(configuration={"vmId": GUID[:-1] + "2"})],
        hosts=[{"resourceId": V, "virtualMachineId": GUID}],
    )
    assert len(rows) == 1 and counts["avdVms"] == 0
    assert any("incarnation" in reason for reason in caveats[V])


def test_conflicting_pool_node_group_cannot_authorize_arbitrary_historical_owner():
    rows, _, caveats = load(pools=[pool(), pool(nodeResourceGroup="different")])
    assert len(rows) == 1
    assert rows[0]["typeDetails"]["nodeResourceGroup"] is None
    assert any("conflicting" in reason for reason in caveats[rows[0]["id"]])
