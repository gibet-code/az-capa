from __future__ import annotations

import ast
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pyarrow as pa
import pytest

import services.odcr_history as history
import services.odcr_simulation_runs as runs
from services.cost_details_projection_loader import ProjectionBatch, ProjectionMetadata, ProjectionSnapshot
from services.cost_details_projection_schema import NATIVE_SCHEMA, extract_evidence
from services.odcr_history import HistoryMatcher, Match, billing_window, compute_hours, open_window, pricing_bucket
from services.odcr_resource_inventory import POOL
from tests.services.test_odcr_coverage import M, V, model, vm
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


def covered(*snapshots, today=date(2026, 12, 28), **options):
    with patch("core.settings.cost_finalization_lag_days", return_value=2):
        return billing_window(metadata(*snapshots, **options), today)


def test_days_collected_before_they_settled_are_not_complete():
    november = snapshot(start=date(2026, 11, 1), end=date(2026, 11, 30))
    december = replace(snapshot(start=date(2026, 12, 1), end=date(2026, 12, 17)),
                       published_at=datetime(2026, 12, 17, 11, 39, tzinfo=timezone.utc))
    window, complete = covered(november, december)
    # Old data moves the window back instead of leaving recent days incomplete.
    assert (window["start"], window["end"]) == ("2026-11-16", "2026-12-15")
    assert len(complete) == 30
    # The lag still counts from today for data collected today.
    fresh = replace(december, end=date(2026, 12, 28), published_at=datetime(2026, 12, 28, tzinfo=timezone.utc))
    assert covered(november, fresh)[0]["end"] == "2026-12-26"


def test_a_source_collected_earlier_leaves_later_days_incomplete():
    late = replace(snapshot("late", start=date(2026, 11, 1), end=date(2026, 12, 17)),
                   published_at=datetime(2026, 12, 19, tzinfo=timezone.utc))
    early = replace(late, source_id="early", published_at=datetime(2026, 12, 17, tzinfo=timezone.utc))
    window, complete = covered(late, early, enabled=("late", "early"))
    assert window["end"] == "2026-12-17"
    assert len(complete) == 28 and complete[-1] == "2026-12-15"


def window(loader, columns=("Quantity",)):
    with patch("core.settings.cost_finalization_lag_days", return_value=2):
        with open_window(loader, TODAY, list(columns)) as (meta, selected, complete, read):
            return selected, len(complete), read and [row for batch in read.batches() for row in batch.records.to_pylist()]


def test_window_comes_from_metadata_and_reads_one_generation_once():
    loader = Loader(metadata(snapshot()), [record()])
    assert window(loader) == ({"start": "2026-11-02", "end": "2026-12-01", "days": 30}, 30, [{"Quantity": 2.}])
    assert loader.scans == 1 and len(loader.opens) == 2
    for meta in (None, metadata(enabled=())):
        assert window(Loader(meta)) == (None, 0, None)


def test_generation_changes_are_retried_then_refused():
    a, b = metadata(snapshot()), metadata(snapshot(), generation="b")
    loader = Loader(generations=[a, b, a, b, a, b])
    with pytest.raises(RuntimeError, match="generation changed repeatedly"):
        window(loader)
    assert len(loader.opens) == 6 and loader.scans == 0
    assert window(Loader(records=[record()], generations=[a, b, b, b]))[2] == [{"Quantity": 2.}]


def test_missing_enabled_sources_and_gaps_leave_days_incomplete():
    _, complete = covered(
        snapshot("source"), snapshot("retained", start=date(2026, 11, 2), end=date(2026, 11, 15)),
        snapshot("retained", start=date(2026, 11, 17)), today=TODAY,
    )
    assert len(complete) == 29 and "2026-11-16" not in complete
    assert covered(snapshot("source"), enabled=("source", "never-collected"), today=TODAY)[1] == []


def match(rows, resource_id, pool_name=None, *, cluster=None, group=None, name=None, conflicts=None):
    return HistoryMatcher(rows).match(resource_id, pool_name, cluster, group, name, conflicts)


def test_vms_and_scale_sets_match_by_exact_id_only():
    rows = [vm(), model()]
    assert match(rows, V.upper(), name="n") == Match(V, (V, "n"))
    assert match(rows, M, name="n") == Match(M, (M, "n"))
    for resource_id in (M + "/virtualmachines/0", V + "-other", None, "/subscriptions/sub"):
        assert match(rows, resource_id).target is None
    # Without a reliable name, the owner is known but the instance is not.
    assert match(rows, M) == match(rows, M, name=None, conflicts="VmName") == Match(M)


def test_pools_match_replaced_scale_sets_by_unique_explicit_evidence():
    source = pool()
    pool_id = source["id"] + "/agentpools/system"
    canonical = {**source, "id": pool_id, "resourceType": POOL,
                 "typeDetails": {"nodeResourceGroup": "rg", "clusterName": "cluster"}}
    replaced = M + "-replaced"
    assert match([canonical], replaced, "system", name="n") == Match(pool_id, (replaced, "n"))
    assert match([canonical], replaced, "system", cluster="cluster", group=source["resourceGroup"]).target == pool_id
    # Evidence that is missing, contradictory or shared never picks an owner.
    assert match([canonical], replaced) == Match()
    assert match([canonical], replaced, conflicts="AksPoolName").target is None
    assert match([canonical], replaced, "system", cluster="other") == Match()
    assert match([canonical], replaced, "system", conflicts="AksClusterName").target is None
    assert match([canonical, {**canonical, "id": pool_id + "-twin"}], replaced, "system").target is None
    assert match([canonical], replaced, "deleted") == Match()
    assert match([canonical], replaced.replace("/sub/", "/elsewhere/"), "system") == Match()


@pytest.mark.parametrize("model,term,bucket", [
    (" OnDemand ", "", "PAYG"), ("SPOT", None, "Spot"),
    *[("Reservation", term, "RI 1y") for term in ("12", "1Year", "P1Y")],
    *[("SavingsPlan", term, "SP 3y") for term in ("36", "3Years", "3Year", "P3Y")],
    ("Reservation", "mystery", "Unknown"), (None, None, "Unknown"), ("future", "", "Unknown"),
])
def test_pricing_tokens(model, term, bucket):
    assert pricing_bucket(model, term) == bucket


@pytest.mark.parametrize("quantity,unit,hours", [
    (60., "1 Minute", 1.), (0., "1 Hour", 0.), (-2., "1 Hour", -2.),
    (None, "1 Hour", None), (1., "1 GB", None), (1., "", None), (1., None, None),
])
def test_hours_convert_units_and_never_turn_missing_values_into_zero(quantity, unit, hours):
    assert compute_hours(quantity, unit) == hours


def test_consumers_use_only_the_public_projection_loader():
    for module in (history, runs):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        dependencies = [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                        and "cost_details" in (node.module or "")]
        assert dependencies == ["services.cost_details_projection_loader"]
