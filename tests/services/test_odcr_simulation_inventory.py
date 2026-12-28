from __future__ import annotations

from unittest.mock import patch

from services.odcr_resource_inventory import POOL, VM, VMSS
from services.odcr_simulation_inventory import load_selection
from tests.services.test_odcr_coverage import M, V, model, vm
from tests.services.test_odcr_resource_inventory import pool

POOL_ID = pool()["id"].lower() + "/agentpools/system"


def load(ids, *, vms=(), models=(), pools=(), mappings=None, locations=()):
    queries = []

    def graph(query, token, *, subscription_ids=None):
        assert token == "caller"
        queries.append((query, subscription_ids))
        if "'microsoft.containerservice/managedclusters'" in query:
            return [dict(row) for row in pools]
        if "'microsoft.compute/virtualmachinescalesets'" in query:
            return [dict(row) for row in models]
        return [dict(row) for row in vms if subscription_ids or f"'{row['id'].lower()}'" in query]

    with patch("services.odcr_simulation_inventory.run_graph_query", side_effect=graph), patch(
        "services.zone_mapping.pipeline.get_mappings", return_value=mappings or {},
    ), patch("services.compute_skus.pipeline.enrich_vm_rows", side_effect=lambda rows: rows):
        return *load_selection("caller", ids, locations), queries


def test_a_vm_is_read_by_id_with_its_creation_date_zone_and_failed_checks():
    row = {**vm(), "logicalZones": ["2"]}
    row["configuration"] = {**row["configuration"], "timeCreated": "2026-11-05T10:20:30.1234567+00:00"}
    subscription, location = V.split("/")[2], row["location"].lower()
    mapping = {(subscription, location): {"1": "az-1", "2": "az-3"}}
    (result,), mappings, queries = load([V], vms=[row], mappings=mapping)
    assert len(queries) == 1 and V in queries[0][0]
    assert (result["id"], result["resourceType"], result["created"], result["zones"]) == (V, VM, "2026-11-05", ["az-3"])
    assert result["size"] == row["vmSize"] and "Passed" not in result["requirements"].values()
    assert mappings == [{"subscriptionId": subscription, "location": location,
                         "logicalToPhysical": {"1": "az-1", "2": "az-3"}}]
    # An unresolved mapping is unknown, not regional.
    assert load([V], vms=[row])[0][0]["zones"] == ["unknown"]
    assert load([V], vms=[{**row, "logicalZones": None}])[0][0]["zones"] == []


def test_invisible_or_out_of_scope_resources_are_missing():
    assert load([V])[0] == []
    assert load([V], vms=[vm()], locations=["elsewhere"])[0] == []


def test_a_large_selection_reads_whole_subscriptions_but_returns_only_what_was_selected():
    ids = [f"{V}-{index}" for index in range(501)]
    other = {**vm(), "id": V + "-not-selected"}
    result, _, queries = load(ids, vms=[*({**vm(), "id": value} for value in ids[:-1]), other])
    assert [subscriptions for _, subscriptions in queries] == [(V.split("/")[2],)]
    assert {row["id"] for row in result} == set(ids[:-1]), "a VM that is no longer visible stays missing"
    assert len(load(ids[:500])[2]) == 5


def test_a_scale_set_owned_by_a_pool_cannot_be_selected_on_its_own():
    source = pool()
    backing = {**model(), "subscriptionId": source["subscriptionId"], "resourceGroup": source["nodeResourceGroup"],
               "poolName": source["name"]}
    result, _, queries = load([M, POOL_ID], models=[backing], pools=[source])
    assert [(row["id"], row["resourceType"], row["created"]) for row in result] == [(POOL_ID, POOL, None)]
    assert result[0]["typeDetails"]["nodeResourceGroup"] == source["nodeResourceGroup"]
    assert all(subscriptions for _, subscriptions in queries)
    standalone = {**model(), "modelConfiguration": {**(model().get("modelConfiguration") or {}),
                                                   "timeCreated": "2026-01-02T00:00:00Z"}}
    (row,), _, _ = load([M], models=[standalone])
    assert (row["resourceType"], row["created"]) == (VMSS, "2026-01-02")


def test_a_pool_reported_in_several_node_groups_matches_no_history():
    source = pool()
    (row,), _, _ = load([POOL_ID], pools=[source, {**source, "nodeResourceGroup": "other"}])
    assert row["typeDetails"]["nodeResourceGroup"] is None
