from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
import math
from types import SimpleNamespace
from unittest.mock import patch

import pyarrow as pa
import pytest

from services.cost_details_projection_loader import ProjectionBatch, ProjectionMetadata, ProjectionSnapshot
from services.cost_details_projection_schema import NATIVE_SCHEMA, extract_evidence
from services.odcr_history import pricing_bucket
from services.odcr_plan import StableSum, aggregate_history
from services.odcr_resource_inventory import VM, VMSS, POOL
from tests.services.test_odcr_coverage import V, M, vm, model
from tests.services.test_odcr_resource_inventory import pool

TODAY = date(2026, 12, 3)
DAY = date(2026, 12, 1)
# Collected two days after the last day, the configured lag.
STAMP = datetime(2026, 12, 3, tzinfo=timezone.utc)


def snapshot(source="source", start=date(2026, 11, 1), end=DAY, **kwargs):
    return ProjectionSnapshot(source, "private-billing-scope", "opaque-source", start.replace(day=1),
                              start, end, STAMP, None, None, 100, 100, **kwargs)


def metadata(*snapshots, enabled=("source",), generation="generation"):
    return ProjectionMetadata(generation, STAMP, "AmortizedCost", 1, enabled, tuple(snapshots))


def record(resource_id=V, **overrides):
    return {
        "Date": DAY, "ResourceId": resource_id, "Quantity": 2., "UnitOfMeasure": "1 Hour",
        "CostInBillingCurrency": 3., "BillingCurrency": "USD", "PricingModel": "OnDemand",
        "Term": None, "AdditionalInfo": None, "Tags": None, **overrides,
    }


class Loader:
    def __init__(self, meta=None, records=(), *, generations=None, error=None):
        self.meta = meta
        self.records = list(records)
        self.generations = iter(generations) if generations else None
        self.opens = []
        self.scans = 0
        self.error = error

    @contextmanager
    def open(self, start, end, columns=None):
        self.opens.append((start, end, columns))
        meta = next(self.generations) if self.generations else self.meta

        def batches():
            assert columns != ["Date"], "Metadata probe must not consume batches"
            self.scans += 1
            if self.error:
                raise self.error
            if self.records:
                # Several bounded batches exercise cancellation and compensation merges.
                for index in range(0, len(self.records), 2):
                    native = pa.RecordBatch.from_pylist(self.records[index:index + 2], schema=NATIVE_SCHEMA)
                    yield ProjectionBatch(extract_evidence(native).select(columns), meta.snapshots[0])
        yield SimpleNamespace(metadata=meta, available=meta is not None, batches=batches)


def aggregate(records=(), rows=None, meta=None, **kwargs):
    rows = deepcopy(rows if rows is not None else [vm()])
    loader = Loader(meta if meta is not None else metadata(snapshot()), records)
    with patch("core.settings.cost_finalization_lag_days", return_value=2):
        report_meta, details = aggregate_history(rows, loader, today=TODAY, **kwargs)
    return rows, report_meta, details, loader


def test_shared_window_metadata_probe_and_committed_zero_days():
    rows, meta, details, loader = aggregate([record()])
    assert meta["window"] == {"start": "2026-11-02", "end": "2026-12-01", "days": 30}
    assert meta["coverage"]["state"] == "complete"
    assert loader.scans == 1 and len(loader.opens) == 2
    assert rows[0]["period"]["hours"]["value"] == 2
    assert details[V]["daily"][0]["hours"]["value"] == 0
    assert details[V]["daily"][-1]["hours"]["value"] == 2
    assert "private-billing-scope" not in str((meta, details))


@pytest.mark.parametrize("meta,projection_state,coverage_state", [
    (None, "unavailable", "unavailable"),
    (metadata(enabled=()), "empty", "unavailable"),
    (metadata(snapshot()), "available", "complete"),
])
def test_unavailable_empty_generation_and_zero_match_are_distinct(meta, projection_state, coverage_state):
    rows = [vm()]
    loader = Loader(meta)
    result, details = aggregate_history(rows, loader, today=TODAY)
    assert result["projectionState"] == projection_state
    assert result["coverage"]["state"] == coverage_state
    assert rows[0]["period"]["hours"]["value"] == (0 if meta and meta.snapshots else None)
    assert V in details


def test_missing_enabled_and_retained_disabled_sources_and_cross_month_gaps():
    meta = metadata(
        snapshot("source", end=DAY),
        snapshot("retained", start=date(2026, 11, 2), end=date(2026, 11, 15)),
        snapshot("retained", start=date(2026, 11, 17), end=DAY),
        enabled=("source", "never-collected"),
    )
    rows, result, details, _ = aggregate([record()], meta=meta)
    assert result["window"]["end"] == "2026-12-01"
    assert result["coverage"]["sourceCount"] == 3
    assert result["coverage"]["completeDates"] == []
    assert rows[0]["period"]["hours"]["state"] == "partial"
    assert details[V]["daily"][0]["hours"]["value"] is None


def test_generation_churn_is_bounded_and_never_consumes_mismatched_read():
    a, b = metadata(snapshot()), metadata(snapshot(), generation="b")
    loader = Loader(generations=[a, b, a, b, a, b])
    with pytest.raises(RuntimeError, match="generation changed repeatedly"):
        aggregate_history([vm()], loader, today=TODAY)
    assert len(loader.opens) == 6 and loader.scans == 0
    loader = Loader(records=[record()], generations=[a, b, b, b])
    aggregate_history([vm()], loader, today=TODAY)
    assert len(loader.opens) == 4 and loader.scans == 1


def test_read_errors_are_explicit_not_unavailable_success():
    loader = Loader(metadata(snapshot()), error=RuntimeError("reader protection lost"))
    with pytest.raises(RuntimeError, match="protection lost"):
        aggregate_history([vm()], loader, today=TODAY)


def test_empty_authorized_population_probes_coverage_without_scanning_billing():
    loader = Loader(metadata(snapshot()), error=RuntimeError("billing must not be scanned"))
    result, details = aggregate_history([], loader, today=TODAY)
    assert result["coverage"]["state"] == "complete"
    assert details == {} and loader.scans == 0


def test_all_matched_fragments_costs_and_units_without_charge_classification():
    rows, _, details, _ = aggregate([
        record(Quantity=60., UnitOfMeasure="1 Minute", CostInBillingCurrency=0.),
        record(Quantity=None, CostInBillingCurrency=-2., PricingModel="future"),
        record(Quantity=4., UnitOfMeasure="1 GB", BillingCurrency="EUR"),
        record(Quantity=0., CostInBillingCurrency=-.000001),
        record(V + "-invisible", CostInBillingCurrency=999.),
    ])
    period = rows[0]["period"]
    assert period["hours"]["value"] == 1 and period["hours"]["state"] == "partial"
    assert period["costs"] == [{"currency": "EUR", "amount": 3.}, {"currency": "USD", "amount": -2.000001}]
    unknown = next(item for item in details[V]["pricingMix"] if item["bucket"] == "Unknown")
    assert unknown["costs"][0]["amount"] == -2
    rows, *_ = aggregate([record(Quantity=None)])
    assert rows[0]["period"]["hours"]["value"] is None
    assert rows[0]["period"]["costs"][0]["amount"] == 3


def test_uniform_vmss_exact_id_only_no_child_or_name_fallback():
    rows, _, details, _ = aggregate([
        record(M.upper(), AdditionalInfo='{"VMName":"one"}'),
        record(M, AdditionalInfo='{"VMName":"one","VMSSName":"model"}'),
        record(M + "/virtualmachines/child", AdditionalInfo='{"VMName":"child"}'),
        record(V, AdditionalInfo='{"VMSSName":"model"}'),
    ], rows=[model()])
    assert rows[0]["period"]["hours"]["value"] == 4
    assert details[M]["daily"][-1]["distinctInstances"]["value"] == 1


def test_aks_replaced_models_unique_explicit_pool_evidence_and_no_historical_population():
    p = pool()
    pool_id = p["id"] + "/agentpools/system"
    canonical = {**p, "id": pool_id, "resourceType": POOL, "typeDetails": {
        "nodeResourceGroup": "rg", "clusterName": "cluster",
    }}
    rows, _, details, _ = aggregate([
        record(M + "-replaced", Tags='{"aks-managed-poolName":"SYSTEM"}',
               AdditionalInfo='{"VMName":"instance"}'),
        record(M + "-new", Tags='{"aks-managed-poolName":"system"}',
               AdditionalInfo='{"VMName":"instance"}'),
        record(M, Tags='{"aks-managed-poolName":"deleted"}'),
        record(M, Tags=None),
        record(M, Tags='{"aks-managed-poolName":"system","AKS-managed-poolName":"other"}'),
        record(M, Tags='{"aks-managed-poolName":"system","aks-managed-cluster-name":"other"}'),
    ], rows=[canonical])
    assert len(rows) == 1 and rows[0]["period"]["hours"]["value"] == 4
    assert details[pool_id]["daily"][-1]["distinctInstances"]["value"] == 2
    assert any("conflicting" in reason for reason in details[pool_id]["caveats"])
    rows, *_ = aggregate([record(M, Tags='{"aks-managed-poolName":"system"}')],
                         rows=[canonical, {**canonical, "id": pool_id + "-other"}])
    assert all(row["period"]["hours"]["value"] == 0 for row in rows)


def test_ea_tags_without_outer_braces_match_like_braced_tags():
    p = pool()
    canonical = {**p, "id": p["id"] + "/agentpools/system", "resourceType": POOL,
                 "typeDetails": {"nodeResourceGroup": "rg", "clusterName": "cluster"}}

    def result(wrap):
        rows, _, details, _ = aggregate([
            record(M + "-replaced", Tags=wrap('"team": "a, {b}","aks-managed-poolName": "system"')),
            record(M, Tags=wrap('"aks-managed-poolName": "former"')),
            record(M, Tags=wrap('"aks-managed-poolName": "system","AKS-managed-poolName": "other"')),
            record(M, Tags=wrap('"aks-managed-poolName": "system')),
        ], rows=[canonical])
        return rows[0]["period"], details[canonical["id"]]["caveats"]

    unbraced = result(lambda tags: tags)
    assert unbraced == result(lambda tags: "{" + tags + "}") == result(lambda tags: " {" + tags + "} ")
    assert unbraced[0]["hours"] == {"value": 2., "state": "complete", "reasons": []}
    assert unbraced[0]["observationCount"] == 1
    assert len(unbraced[1]) == 2


@pytest.mark.parametrize("complete", [True, False])
def test_historical_pool_notice_lists_period_hours_on_only_shared_node_group_pools(complete):
    p = pool()
    canonical = {**p, "id": p["id"] + "/agentpools/system", "resourceType": POOL,
                 "typeDetails": {"nodeResourceGroup": "rg", "clusterName": "cluster"}}
    sibling = {**canonical, "id": p["id"] + "/agentpools/user", "name": "user"}
    unrelated = {**canonical, "id": p["id"] + "/agentpools/other", "name": "other",
                 "typeDetails": {"nodeResourceGroup": "elsewhere", "clusterName": "cluster"}}
    rows, _, details, loader = aggregate([
        record(M + "-old", Tags='{"aks-managed-poolName":"system"}'),
        record(M, Quantity=60., UnitOfMeasure="1 Minute", Tags='{"aks-managed-poolName":"zeta"}'),
        record(M, Quantity=60., UnitOfMeasure="1 Minute", Tags='{"aks-managed-poolName":"zeta"}'),
        record(M, Date=date(2026, 11, 3), Quantity=-.75, Tags='{"aks-managed-poolName":"zeta"}'),
        record(M, Quantity=.616678, Tags='{"aks-managed-poolName":"alpha"}'),
        record(M.replace("/subscriptions/sub/", "/subscriptions/other/"),
               Tags='{"aks-managed-poolName":"outside"}'),
    ], rows=[canonical, sibling, unrelated],
        meta=metadata(snapshot(), enabled=("source",) if complete else ("source", "missing")))
    quality = "" if complete else "; partial"
    expected = (
        "Billing history includes pools not found in the current pool list: "
        f"alpha (0.62 compute-hours in this report's period{quality}), "
        f"zeta (1.25 compute-hours in this report's period{quality}). Their records are excluded. "
        "This notice appears on all pools sharing the node resource group."
    )
    assert details[canonical["id"]]["caveats"] == [expected]
    assert details[sibling["id"]]["caveats"] == [expected]
    assert details[unrelated["id"]]["caveats"] == []
    unobserved = 0. if complete else None
    assert [row["period"]["hours"]["value"] for row in rows] == [2., unobserved, unobserved]
    assert rows[0]["period"]["costs"] == [{"currency": "USD", "amount": 3.}]
    assert loader.scans == 1


@pytest.mark.parametrize("quantities,unit,expected", [
    ([60., None], "1 Minute", "1.00 compute-hours in this report's period; partial"),
    ([None], "1 Hour", "compute-hours unavailable in this report's period"),
    ([1.], "1 GB", "compute-hours unavailable in this report's period"),
    ([0.], "1 Hour", "0.00 compute-hours in this report's period"),
    ([-2.], "1 Hour", "-2.00 compute-hours in this report's period"),
    ([-1e-12], "1 Hour", "-<0.01 compute-hours in this report's period"),
])
def test_historical_pool_notice_preserves_hours_quality_and_signed_values(quantities, unit, expected):
    p = pool()
    canonical = {**p, "id": p["id"] + "/agentpools/system", "resourceType": POOL,
                 "typeDetails": {"nodeResourceGroup": "rg", "clusterName": "cluster"}}
    rows, _, details, _ = aggregate([
        record(M, Quantity=quantity, UnitOfMeasure=unit, Tags='{"aks-managed-poolName":"former"}')
        for quantity in quantities
    ], rows=[canonical])
    assert details[canonical["id"]]["caveats"] == [
        "Billing history includes pools not found in the current pool list: "
        f"former ({expected}). Their records are excluded. "
        "This notice appears on all pools sharing the node resource group."
    ]
    assert rows[0]["period"]["observationCount"] == 0


def test_historical_pool_notice_retains_separate_missing_and_conflicting_evidence_warning():
    p = pool()
    canonical = {**p, "id": p["id"] + "/agentpools/system", "resourceType": POOL,
                 "typeDetails": {"nodeResourceGroup": "rg", "clusterName": "cluster"}}
    _, _, details, _ = aggregate([
        record(M, Tags='{"aks-managed-poolName":"former"}'),
        record(M),
        record(M, Tags='{"aks-managed-poolName":"system","AKS-managed-poolName":"conflict"}'),
    ], rows=[canonical])
    notices = details[canonical["id"]]["caveats"]
    assert len(notices) == 2
    assert "Some historical ownership evidence is missing, conflicting or ambiguous" in notices[0]
    assert "former (2.00 compute-hours" in notices[1]
    assert "conflict" not in notices[1]


def test_distinct_missing_or_conflicting_identity_never_becomes_row_count():
    for info in (None, '{"VMName":"a","vmname":"b"}'):
        _, _, details, _ = aggregate([record(M, AdditionalInfo=info)], rows=[model()])
        assert details[M]["daily"][-1]["distinctInstances"]["value"] is None
        assert details[M]["daily"][-1]["distinctInstances"]["state"] == "unavailable"


@pytest.mark.parametrize("model,term,bucket", [
    (" OnDemand ", "", "PAYG"), ("SPOT", None, "Spot"),
    *[("Reservation", term, "RI 1y") for term in ("12", "1Year", "P1Y")],
    *[("SavingsPlan", term, "SP 3y") for term in ("36", "3Years", "3Year", "P3Y")],
    ("Reservation", "mystery", "Unknown"), (None, None, "Unknown"), ("future", "", "Unknown"),
])
def test_pricing_tokens(model, term, bucket):
    assert pricing_bucket(model, term) == bucket


@pytest.mark.parametrize("quantities,models,eligible", [
    ([2., -1.], ["OnDemand", "Spot"], False), ([2., -1.], ["OnDemand", "OnDemand"], True),
    ([0.], ["OnDemand"], False), ([-1.], ["Spot"], False),
])
def test_signed_percentage_eligibility(quantities, models, eligible):
    _, _, details, _ = aggregate([
        record(Quantity=quantity, PricingModel=model) for quantity, model in zip(quantities, models)
    ])
    mix = details[V]["pricingMix"]
    assert all((item["percentage"] is not None) == eligible for item in mix)


def test_stable_sums_daily_mix_and_cost_reconciliation_preserve_tiny_signed_values():
    values = [1e16, 1., -1e16, -1e-12] * 25
    rows, _, details, _ = aggregate([
        record(Quantity=value, CostInBillingCurrency=value,
               PricingModel="Spot" if index % 2 else "OnDemand")
        for index, value in enumerate(values)
    ])
    expected = math.fsum(values)
    assert rows[0]["period"]["hours"]["value"] == expected
    assert rows[0]["period"]["costs"][0]["amount"] == expected
    assert details[V]["daily"][-1]["hours"]["value"] == expected
    for value in (1e-30, -1e-30, 0.):
        rows, *_ = aggregate([record(Quantity=value, CostInBillingCurrency=value)])
        assert rows[0]["period"]["hours"]["value"] == value
        assert rows[0]["period"]["costs"][0]["amount"] == value
    with pytest.raises(ValueError, match="non-finite"):
        StableSum().add(float("inf"))


def test_compensation_survives_daily_and_bucket_merges_independently_per_currency():
    from collections import defaultdict
    from datetime import timedelta

    amounts = [1e15, -1e15, 1., -1e-14, -3., 9e-20] * 40
    records = [
        record(
            Date=DAY - timedelta(days=index % 30), Quantity=amount, CostInBillingCurrency=amount,
            BillingCurrency="EUR" if index % 5 else "USD",
            PricingModel="Spot" if index % 7 else "future",
        )
        for index, amount in enumerate(amounts)
    ]
    rows, _, details, _ = aggregate(records)
    assert rows[0]["period"]["hours"]["value"] == math.fsum(amounts)
    by_currency = defaultdict(list)
    for row in records:
        by_currency[row["BillingCurrency"]].append(row["CostInBillingCurrency"])
    assert rows[0]["period"]["costs"] == [
        {"currency": currency, "amount": math.fsum(values)} for currency, values in sorted(by_currency.items())
    ]
    assert details[V]["percentageReason"] is not None


def test_tiny_negative_bucket_withholds_mix_without_tolerance_clipping():
    _, _, details, _ = aggregate([
        record(Quantity=10.), record(Quantity=-1e-30, PricingModel="Spot"),
    ])
    assert all(bucket["percentage"] is None for bucket in details[V]["pricingMix"])
    spot = next(bucket for bucket in details[V]["pricingMix"] if bucket["bucket"] == "Spot")
    assert spot["hours"]["value"] == -1e-30


def test_consumer_imports_only_public_projection_loader():
    import ast
    from pathlib import Path
    import services.odcr_history as history
    import services.odcr_plan as plan

    for module in (plan, history):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        dependencies = [
            node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
            and "cost_details" in (node.module or "")
        ]
        assert dependencies == ["services.cost_details_projection_loader"]
