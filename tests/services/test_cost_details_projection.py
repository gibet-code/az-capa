from __future__ import annotations

import csv
import io
import math
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from azure.core.exceptions import HttpResponseError

from services.cost_details import CostDetailsPipeline
from services.cost_details_projection import CostDetailsProjectionPipeline
from services.cost_details_projection_loader import CostDetailsProjectionLoader, ProjectionMetadata, ProjectionSnapshot
from services.cost_details_projection_schema import (
    NATIVE_SCHEMA, SCHEMA, TRANSFORM_VERSION, extract_evidence, project_batch, resolve_columns, vm_row_mask,
)
from services.cost_details_reader import CostDetailsInputs, CostDetailsReader
from storage.cost_details_projection_store import CostDetailsProjectionStore
from storage.cost_details_store import CostDetailsStore
from tests.storage._fake_blob import FakeContainer


def evidence(**overrides):
    return {
        "Date": ["11/01/2026", "2026-11-02", "2026-11-02"],
        "ResourceId": ["/SUBSCRIPTIONS/A/VM", "", "/SUBSCRIPTIONS/B/SPOT"],
        "Quantity": [24.0, None, -0.00000000001], "UnitOfMeasure": ["1 Hour", None, "unknown"],
        "Cost": [1.0, -0.25, 0.0000000000001], "BillingCurrencyCode": ["EUR", "USD", "EUR"],
        "PricingModel": ["Reservation", "OnDemand", "Spot"],
        "Term": ["12", "", "P1Y"], "ChargeType": ["Usage", "Refund", "Correction"],
        "MeterCategory": ["Virtual Machines"] * 3,
        "AdditionalInfo": ['{"UsageType":"ComputeHR"}', None, '{"unknown":true}'],
        "Tags": ['{"aks-managed-poolName":"pool"}', None, '{"keep":" all " }'],
        **overrides,
    }


def test_aliases_nullability_signed_precision_and_intact_evidence():
    values = evidence()
    values["CostInBillingCurrency"] = values["Cost"]
    batch = pa.RecordBatch.from_pydict(values)
    result = project_batch(batch, resolve_columns(batch.schema.names))
    assert result.schema == NATIVE_SCHEMA
    records = result.to_pylist()
    assert len(records) == 3
    assert records[0]["ResourceId"] == "/subscriptions/a/vm"
    assert records[1]["ResourceId"] is None
    assert records[1]["Quantity"] is None
    assert records[1]["CostInBillingCurrency"] == -0.25
    assert records[2]["Quantity"] == -1e-11
    assert records[2]["CostInBillingCurrency"] == 1e-13
    for name in ("UnitOfMeasure", "Term", "PricingModel", "AdditionalInfo", "Tags"):
        assert result.column(name).to_pylist() == values[name]
    for optional in ("Term", "Tags", "AdditionalInfo"):
        del values[optional]
    batch = pa.RecordBatch.from_pydict(values)
    assert project_batch(batch, resolve_columns(batch.schema.names)).column("Tags").null_count == 3


@pytest.mark.parametrize("changes", [
    {"Date": ["invalid"] * 3}, {"Date": [None] * 3},
    {"Quantity": [float("inf"), 1, 1]}, {"Quantity": [True] * 3},
    {"Cost": [float("nan"), 1, 1]}, {"Cost": [None] * 3},
    {"BillingCurrencyCode": ["EUR", "", "USD"]},
    {"CostInBillingCurrency": [1, 1, 1]}, {"Tags": [123] * 3},
    {"MeterCategory": [123] * 3}, {"metercategory": ["Storage"] * 3},
])
def test_malformed_values_and_conflicting_aliases_fail(changes):
    batch = pa.RecordBatch.from_pydict(evidence(**changes))
    with pytest.raises((ValueError, pa.ArrowInvalid)):
        project_batch(batch, resolve_columns(batch.schema.names))
        vm_row_mask(batch, resolve_columns(batch.schema.names))


@pytest.mark.parametrize("wrap", ["%s", "{%s}", "  {%s} "])
def test_evidence_extraction_is_format_neutral_and_keeps_conflicts_distinct_from_missing(wrap):
    cases = [
        ('"team": "a, {b}","aks-managed-poolName": " System "', '{"VMName":"Node-1","ServiceType":"Standard_D4s_v5"}',
         ("system", None, "node-1", None)),
        ('"aks-managed-poolName": "a","AKS-managed-poolName": "b"', '{"VMName":"x","vmname":"y"}',
         (None, None, None, "AksPoolName,VmName")),
        ('"aks-managed-poolName": "a","aks-managed-poolname": "A"', None, ("a", None, None, None)),
        ('"aks-managed-poolName": "a","aks-managed-cluster-name": 7', '{}', ("a", "", None, None)),
        (r'"aks-managed-pool\u004eame": "escaped"', '[1]', ("escaped", None, None, None)),
        ('"aks-managed-poolName": "truncated', '{"VMName":', (None, None, None, None)),
        ('"other": {"aks-managed-poolName": "nested"}', '{"x":[{"VMName":"nested"}]}', (None, None, None, None)),
        (None, None, (None, None, None, None)),
    ]
    native = pa.RecordBatch.from_pylist([{
        "Date": date(2026, 11, 1), "CostInBillingCurrency": 1., "BillingCurrency": "EUR",
        "Tags": wrap % tags if tags else tags, "AdditionalInfo": info,
    } for tags, info, _ in cases], schema=NATIVE_SCHEMA)
    result = extract_evidence(native)
    assert result.schema == SCHEMA
    assert result.select(NATIVE_SCHEMA.names).equals(native)
    assert [(row["AksPoolName"], row["AksClusterName"], row["VmName"], row["EvidenceConflicts"])
            for row in result.to_pylist()] == [expected for _, _, expected in cases]
    assert result.column("VmSize").to_pylist() == ["standard_d4s_v5"] + [None] * (len(cases) - 1)


def test_missing_required_column_fails_even_for_empty_input_file():
    with pytest.raises(ValueError, match="required columns"):
        resolve_columns(["Date", "Cost"])


class Harness:
    def __init__(self):
        self.container = FakeContainer()
        self.inputs = CostDetailsStore()
        self.store = CostDetailsProjectionStore()
        self.inputs._cached_container = self.container
        self.store._cached_container = self.container
        self.config = {"revision": 1, "sources": [{"sourceId": "one"}, {"sourceId": "never-collected"}]}
        self.reader = CostDetailsReader(self.inputs, configuration=SimpleNamespace(read=lambda: self.config))
        self.builder = CostDetailsProjectionPipeline(
            self.store, self.reader, check_owner=lambda run_id: None,
        )
        self.loader = CostDetailsProjectionLoader(self.store)

    def acquire(self, source="one", generation="input-1", values=None, empty=False):
        prefix = f"cost-details-preview/runs/{generation}/{source}/2026-11/"
        unit = {
            "key": source + "/2026-11", "sourceId": source, "source": {"sourceId": source},
            "scope": "/providers/Microsoft.Billing/billingAccounts/" + source,
            "month": "2026-11", "start": "2026-11-01", "end": "2026-11-30",
            "prefix": prefix, "metric": "AmortizedCost", "generation": generation,
        }
        acquisition = CostDetailsPipeline(self.inputs, check_owner=lambda run_id: None)
        if not empty:
            values = values or evidence()
            stream = io.StringIO(newline="")
            writer = csv.writer(stream)
            writer.writerow(values)
            writer.writerows(zip(*values.values()))
            raw = stream.getvalue().encode()
            raw_name = prefix + "raw/0.csv"
            self.container.get_blob_client(raw_name).upload_blob(raw, overwrite=True)
            position = {"offset": 0}
            while not position.get("done"):
                position = acquisition.convert({
                    "unit": unit, "part": 0, "total": len(raw), "offset": position["offset"],
                    "columns": position.get("columns"),
                })
        completed = acquisition.complete_unit({"unit": unit})
        while not completed["done"]:
            completed = acquisition.complete_unit({"unit": unit, "position": completed["position"]})
        acquisition.publish({"plan": {"generation": generation, "baseGeneration": (
            self.inputs.read_current()[0] or {}
        ).get("generation")}, "summaries": [completed["summary"]]})
        return unit

    def build(self, run_id):
        request = {"runId": run_id}
        self.builder.resolve_plan(request)
        for _ in range(1000):
            result = self.builder.step_batch(request)
            if result["done"]:
                return result
        raise AssertionError("Projection failed to finish within its test budget.")

    def read(self, **kwargs):
        with self.loader.open(date(2026, 11, 1), date(2026, 11, 30), **kwargs) as read:
            return read.metadata, [row for batch in read.batches() for row in batch.records.to_pylist()]

    def published(self):
        return self.store.read_current()[0]["dataset"]


def test_acquisition_projection_loader_reconciliation_and_builder_only_flush():
    h = Harness()
    h.acquire()
    h.acquire("two", "input-2")
    assert h.build("build-1")["status"] == "completed"
    metadata, rows = h.read()
    assert len(rows) == 6
    assert len(metadata.snapshots) == 2
    assert metadata.source_settings_revision == h.config["revision"]
    assert metadata.enabled_source_ids == ("one", "never-collected")
    assert math.fsum(row["CostInBillingCurrency"] for row in rows) == math.fsum([1, -.25, 1e-13] * 2)
    first = h.published()["contributions"]
    writes = len([name for name in h.container.writes if name.endswith(".parquet")])
    assert h.build("unchanged")["status"] == "no_work"
    assert len([name for name in h.container.writes if name.endswith(".parquet")]) == writes
    assert h.read()[0] == metadata
    h.acquire("one", "replacement", evidence(Quantity=[48, None, -1e-11]))
    h.build("build-2")
    updated = h.published()["contributions"]
    assert updated["two/2026-11"] == first["two/2026-11"]
    assert updated["one/2026-11"]["prefix"] != first["one/2026-11"]["prefix"]
    # Upstream flush does not cascade or invoke the builder.
    acquisition = CostDetailsPipeline(h.inputs, check_owner=lambda run_id: None)
    acquisition.flush({"runId": "source-flush", "sourceId": "one"})
    assert len(h.read()[1]) == 6
    h.build("reconcile-removal")
    assert len(h.read()[1]) == 3
    assert [snapshot.source_id for snapshot in h.read()[0].snapshots] == ["two"]
    h.builder.flush({"runId": "builder-flush"})
    while not h.builder.step({"runId": "builder-flush"})["done"]:
        pass
    assert h.read() == (None, [])
    assert len(h.inputs.read_current()[0]["snapshots"]) == 1
    h.build("after-flush")
    assert [snapshot.source_id for snapshot in h.read()[0].snapshots] == ["two"]


@pytest.mark.parametrize("byte_limit,expected_groups", [
    (16 * 1024**2, [8192, 3808]),
    (1, [5461, 5462, 1077]),
])
def test_multi_batch_acquisition_file_streams_through_projection_and_loader(
    monkeypatch, byte_limit, expected_groups,
):
    monkeypatch.setattr("services.cost_details_projection._ROW_GROUP_BYTES", byte_limit)
    h = Harness()
    values = {name: column * 6000 for name, column in evidence(
        MeterCategory=["Virtual Machines", "Storage", "Virtual Machines"],
    ).items()}
    unit = h.acquire(values=values)
    snapshot = h.inputs.committed_snapshots()[unit["key"]]
    assert snapshot["rows"] == 18_000
    assert snapshot["shardCount"] == 1
    h.build("large-input")
    metadata, rows = h.read()
    assert h.published()["contributions"][unit["key"]]["pageCount"] == 1
    assert len(rows) == 12_000
    assert [row["Quantity"] for row in rows] == [24.0, -1e-11] * 6000
    assert [row["Tags"] for row in rows] == [values["Tags"][0], values["Tags"][2]] * 6000
    assert [row["AksPoolName"] for row in rows] == ["pool", None] * 6000
    contribution = h.published()["contributions"][unit["key"]]
    page = h.store.get_json(contribution["prefix"] + "pages/00000000.json")
    file = pq.ParquetFile(io.BytesIO(h.container.data[page["shards"][0]["blob"]]))
    assert [file.metadata.row_group(index).num_rows for index in range(file.num_row_groups)] == expected_groups
    assert len(rows) == sum(expected_groups)


def test_invalid_excluded_late_batch_discards_buffered_rows_and_keeps_published_generation():
    h = Harness()
    h.acquire()
    h.build("good")
    previous = h.read()
    values = {name: column * 6000 for name, column in evidence().items()}
    values["Cost"][-1] = None
    values["MeterCategory"][-1] = "Storage"
    h.acquire(generation="late-invalid", values=values)
    with pytest.raises(ValueError, match="required"):
        h.build("buffered-bad")
    assert h.read() == previous
    assert not any(name.startswith("cost-details-projection/runs/buffered-bad/") and name.endswith(".parquet")
                   for name in h.container.data)


@pytest.mark.parametrize("damage", ["missing-file", "truncated-file", "missing-page", "missing-manifest"])
def test_missing_output_and_version_changes_rebuild_without_resurrecting_removals(damage):
    h = Harness()
    h.acquire()
    h.build("first")
    dataset = h.published()
    contribution = next(iter(dataset["contributions"].values()))
    page = h.store.get_json(contribution["prefix"] + "pages/00000000.json")
    blob = page["shards"][0]["blob"]
    if damage == "missing-file":
        del h.container.data[blob]
    elif damage == "truncated-file":
        h.container.data[blob] = b"truncated"
    elif damage == "missing-page":
        del h.container.data[contribution["prefix"] + "pages/00000000.json"]
    else:
        del h.container.data[dataset["manifest"]]
    assert h.build("repair")["status"] == "completed"
    assert len(h.read()[1]) == 3
    with patch("services.cost_details_projection.TRANSFORM_VERSION", TRANSFORM_VERSION + 1):
        h.build("new-transform")
    assert h.store.read_current()[0]["dataset"]["transformVersion"] == TRANSFORM_VERSION + 1
    # The next normal build replaces the incompatible transform rather than reusing it.
    h.build("normal-transform")
    assert len(h.read()[1]) == 3


def test_empty_committed_snapshot_and_removed_last_input_have_distinct_coverage():
    h = Harness()
    h.acquire(empty=True)
    h.build("empty")
    metadata, rows = h.read()
    assert rows == []
    assert metadata.snapshots[0].end == date(2026, 11, 30)
    root, etag = h.inputs.read_current()
    root["snapshots"] = {}
    h.inputs.commit_current(root, etag)
    h.build("removed")
    metadata, rows = h.read()
    assert metadata.snapshots == ()
    assert rows == []
    assert h.build("still-empty")["status"] == "no_work"
    with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as read:
        assert read.available and read.metadata.snapshots == ()


def test_failed_build_and_failed_authoritative_reads_preserve_entire_previous_generation():
    h = Harness()
    h.acquire()
    h.build("good")
    original = h.read()
    h.acquire("one", "bad", evidence(BillingCurrencyCode=["EUR", "", "USD"]))
    with pytest.raises(ValueError, match="BillingCurrency"):
        h.build("bad-build")
    assert h.read() == original
    with patch.object(h.inputs, "read_current", side_effect=RuntimeError("Storage unavailable")):
        with pytest.raises(RuntimeError, match="unavailable"):
            h.build("unreadable")
    assert h.read() == original
    with patch.object(h.reader.configuration, "read", side_effect=RuntimeError("Settings unavailable")):
        with pytest.raises(RuntimeError):
            h.build("bad-settings")
    assert h.read() == original


def test_active_reader_survives_replacement_and_retirement_grace_boundary():
    h = Harness()
    h.acquire()
    h.build("old")
    retired_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as read:
        old = h.published()
        h.acquire("one", "new-input")
        with patch("services.cost_details_projection.datetime", wraps=datetime) as clock:
            clock.now.return_value = retired_at
            result = h.build("new")
        assert result["status"] == "completed"
        assert result["publishedDataReady"] and result["cleanupPending"]
        retired = h.store.read_current()[0]["retired"][0]
        assert retired["retiredAt"] == retired_at.isoformat()
        assert h.store.get_json(old["manifest"]) == old
        assert sum(batch.records.num_rows for batch in read.batches()) == 3
        assert h.store.exists(old["manifest"])
        with patch("services.cost_details_projection.datetime", wraps=datetime) as clock:
            clock.now.return_value = retired_at + timedelta(hours=24, microseconds=-1)
            assert h.build("before-boundary")["cleanupPending"]
        assert h.store.exists(old["manifest"])
        assert sum(batch.records.num_rows for batch in read.batches()) == 3
    with patch("services.cost_details_projection.datetime", wraps=datetime) as clock:
        clock.now.return_value = retired_at + timedelta(hours=24)
        assert not h.build("cleanup")["cleanupPending"]
    assert not h.store.exists(old["manifest"])
    assert len(h.read()[1]) == 3
    with pytest.raises(RuntimeError, match="closed"):
        list(read.batches())


def test_loader_filters_dates_columns_and_preserves_generation_coverage():
    h = Harness()
    h.acquire()
    h.build("all")
    with h.loader.open(date(2026, 11, 2), date(2026, 11, 2), ["ResourceId", "Quantity"]) as read:
        batches = list(read.batches())
        assert batches[0].snapshot is read.metadata.snapshots[0]
        rows = [row for batch in batches for row in batch.records.to_pylist()]
        assert len(rows) == 2
        assert set(rows[0]) == {"ResourceId", "Quantity"}
        assert read.metadata.snapshots[0].start == date(2026, 11, 1)
    with h.loader.open(date(2026, 12, 1), date(2026, 12, 31)) as read:
        with patch.object(h.store, "open_parquet", side_effect=AssertionError("Unnecessary download")):
            assert list(read.batches()) == []


def test_loader_exposes_immutable_coverage_for_uncollected_empty_and_retained_sources():
    h = Harness()
    with patch("services.cost_details.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 10, tzinfo=timezone.utc)
        h.acquire()
        h.acquire("retained", "excluded-input", evidence(MeterCategory=["Storage"] * 3))
        h.acquire("empty", "empty-input", empty=True)
    h.build("consumer-data")
    inputs = h.inputs.committed_snapshots()
    with h.loader.open(date(2026, 11, 2), date(2026, 11, 2)) as read:
        metadata = read.metadata
        assert read.available and isinstance(metadata, ProjectionMetadata)
        assert metadata.generation == "consumer-data"
        assert metadata.cost_basis == "AmortizedCost"
        assert metadata.published_at == datetime.fromisoformat(h.published()["updatedAt"])
        assert metadata.source_settings_revision == 1
        assert metadata.enabled_source_ids == ("one", "never-collected")
        snapshots = {snapshot.source_id: snapshot for snapshot in metadata.snapshots}
        assert set(snapshots) == {"one", "retained", "empty"}
        one = snapshots["one"]
        assert isinstance(one, ProjectionSnapshot)
        assert one.billing_scope == inputs["one/2026-11"]["scope"]
        assert one.source_generation == "input-1"
        assert one.month == one.start == date(2026, 11, 1)
        assert one.end == date(2026, 11, 30)
        assert one.published_at == datetime.fromisoformat(inputs["one/2026-11"]["updatedAt"])
        assert one.finalized_at == datetime.fromisoformat(inputs["one/2026-11"]["finalizedAt"])
        assert one.finalization_reason == "calendar-policy"
        assert snapshots["retained"].input_row_count == 3
        assert snapshots["retained"].row_count == 0
        assert snapshots["empty"].input_row_count == snapshots["empty"].row_count == 0
        with pytest.raises(FrozenInstanceError):
            setattr(one, "end", date(2026, 11, 2))
        h.config.update(revision=2, sources=[])
        batches = list(read.batches())
        assert sum(batch.records.num_rows for batch in batches) == 2
        assert all(batch.snapshot is one for batch in batches)
        assert metadata.enabled_source_ids == ("one", "never-collected")
        assert metadata.snapshots == read.metadata.snapshots


def test_loader_public_contract_is_unchanged_when_physical_layout_changes():
    h = Harness()
    h.acquire()
    h.build("published")
    before = h.read()
    root, etag = h.store.read_current()
    dataset = root["dataset"]
    contribution = dataset["contributions"]["one/2026-11"]
    page = h.store.get_json(contribution["prefix"] + "pages/00000000.json")
    shard = page["shards"][0]
    h.store.put_parquet("relocated/data.parquet", h.container.data[shard["blob"]])
    shard["blob"] = "relocated/data.parquet"
    contribution["prefix"] = "relocated/"
    h.store.put_json("relocated/pages/00000000.json", page)
    # Storage-only descriptor changes must not change public coverage/provenance.
    for source in (dataset["inputs"]["one/2026-11"], contribution["input"]):
        source.update(prefix="private-input-layout/", manifest="private-input-layout/entry.json",
                      shardCount=500, parquetBytes=12345, backendOnly={"path": "private"})
    dataset["manifest"] = "relocated/entry.json"
    dataset["backendOnly"] = {"path": "private"}
    h.store.put_json(dataset["manifest"], dataset)
    h.store.commit_current(root, etag)
    assert h.read() == before


def test_stale_writer_is_fenced_after_builder_flush():
    h = Harness()
    h.acquire()
    h.builder.resolve_plan({"runId": "stale"})
    h.builder.flush({"runId": "flush"})
    with pytest.raises(ValueError, match="Stale"):
        h.builder.step({"runId": "stale"})


def test_one_bad_contribution_withholds_all_replacements_and_next_run_recovers():
    h = Harness()
    h.acquire()
    h.acquire("two", "two-old")
    h.build("old")
    old = h.read()
    h.acquire("one", "one-new")
    h.acquire("two", "two-bad", evidence(Cost=[1, None, 3]))
    with pytest.raises(ValueError, match="required field"):
        h.build("failure")
    assert h.read() == old
    h.acquire("two", "two-repaired")
    h.build("recover")
    assert h.read()[0].generation == "recover"
    assert len(h.read()[1]) == 6


def test_missing_committed_input_page_is_error_not_authoritative_removal():
    h = Harness()
    unit = h.acquire()
    h.build("first")
    old = h.read()
    h.acquire("one", "replacement")
    manifest = h.inputs.read_current()[0]["snapshots"][unit["key"]]["prefix"] + "manifests/00000000.json"
    del h.container.data[manifest]
    with pytest.raises(ValueError, match="missing"):
        h.build("missing-page")
    assert h.read() == old


def test_reused_contributions_outlive_their_original_generation_and_are_eventually_flushed():
    h = Harness()
    h.acquire()
    h.build("original")
    original = next(iter(h.published()["contributions"].values()))
    h.config["revision"] += 1
    h.config["sources"] = [{"sourceId": "other-never-collected"}]
    h.build("settings-only")
    assert h.published()["contributions"]["one/2026-11"] == original
    assert len(h.read()[1]) == 3
    h.builder.flush({"runId": "flush-all"})
    while not h.builder.step({"runId": "flush-all"})["done"]:
        pass
    assert not any(name.startswith(original["prefix"]) for name in h.container.data)


def test_independent_projection_readers_do_not_acquire_or_renew_leases():
    h = Harness()
    h.acquire()
    h.build("first")
    store = CostDetailsProjectionStore()
    store._cached_container = h.container
    loader = CostDetailsProjectionLoader(store)
    with patch.object(h.store, "pin_snapshot", side_effect=AssertionError("Reader pin")), \
            patch.object(store, "pin_snapshot", side_effect=AssertionError("Reader pin")):
        with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as first:
            with loader.open(date(2026, 11, 1), date(2026, 11, 30)) as second:
                assert first.metadata == second.metadata
                assert sum(batch.records.num_rows for batch in first.batches()) == 3
            assert sum(batch.records.num_rows for batch in first.batches()) == 3
    assert not h.container.leases


def test_flush_bypasses_grace_and_reader_failure_does_not_affect_another_reader():
    h = Harness()
    h.acquire()
    h.build("first")
    published = h.published()
    with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as second:
        with pytest.raises(RuntimeError, match="consumer failed"):
            with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)):
                raise RuntimeError("consumer failed")
        assert sum(batch.records.num_rows for batch in second.batches()) == 3
        h.builder.flush({"runId": "flush"})
        assert h.read() == (None, [])
        while not h.builder.step({"runId": "flush"})["done"]:
            pass
        assert not h.store.exists(published["manifest"])
        with pytest.raises(ValueError, match="page is missing"):
            list(second.batches())
    assert h.inputs.committed_snapshots()


def test_retirement_keeps_shared_contributions_until_last_retained_reference_expires():
    h = Harness()
    h.acquire()
    h.acquire("two", "second-input")
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with patch("services.cost_details_projection.datetime", wraps=datetime) as clock:
        clock.now.return_value = start
        h.build("first")
        original = h.published()
        h.config["revision"] += 1
        h.build("reused")
        assert h.published()["contributions"] == original["contributions"]
        clock.now.return_value = start + timedelta(hours=12)
        h.acquire("one", "replacement-input")
        h.build("replacement")
        # A younger entry must not prevent reclamation of an older eligible one.
        root, etag = h.store.read_current()
        root["retired"].reverse()
        h.store.commit_current(root, etag)
        old_prefix = original["contributions"]["one/2026-11"]["prefix"]
        shared_prefix = original["contributions"]["two/2026-11"]["prefix"]
        # Staging expiry must not mistake old, still-referenced files for garbage.
        for name in h.container.data:
            if name.startswith((old_prefix, shared_prefix)):
                h.container.modified[name] = datetime(2000, 1, 1, tzinfo=timezone.utc)
        clock.now.return_value = start + timedelta(hours=24)
        assert h.build("collect-first")["cleanupPending"]
        assert not h.store.exists(original["manifest"])
        assert any(name.startswith(old_prefix) for name in h.container.data)
        assert any(name.startswith(shared_prefix) for name in h.container.data)
        clock.now.return_value = start + timedelta(hours=36)
        assert not h.build("collect-reused")["cleanupPending"]
        assert not any(name.startswith(old_prefix) for name in h.container.data)
        assert any(name.startswith(shared_prefix) for name in h.container.data)
        assert len(h.read()[1]) == 6


def test_retirement_uses_pointer_switch_time_not_retry_reused_manifest_creation_time():
    h = Harness()
    h.acquire()
    h.build("first")
    h.acquire("one", "new-input")
    request = {"runId": "replacement"}
    h.builder.resolve_plan(request)
    while h.store.read_checkpoint(h.builder._checkpoint("replacement"))["phase"] != "publish":
        h.builder.step(request)
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with patch("services.cost_details_projection.datetime", wraps=datetime) as clock:
        clock.now.return_value = start
        with patch.object(h.store, "commit_current", side_effect=RuntimeError("Publication interrupted")):
            with pytest.raises(RuntimeError, match="interrupted"):
                h.builder.step(request)
        clock.now.return_value = start + timedelta(days=2)
        while not h.builder.step(request)["done"]:
            pass
    root, _ = h.store.read_current()
    assert root["dataset"]["updatedAt"] == start.isoformat()
    assert root["retired"][0]["retiredAt"] == (start + timedelta(days=2)).isoformat()


def test_projection_flush_resumes_after_partial_deletion_without_touching_acquisition():
    h = Harness()
    h.acquire()
    h.build("first")
    old = h.published()
    h.builder.flush({"runId": "flush"})
    with patch.object(h.store, "delete_step", side_effect=RuntimeError("Deletion interrupted")):
        with pytest.raises(RuntimeError, match="interrupted"):
            h.builder.step({"runId": "flush"})
    assert not h.store.exists(old["manifest"])
    assert h.read() == (None, [])
    h.builder.flush({"runId": "flush"})
    while not h.builder.step({"runId": "flush"})["done"]:
        pass
    assert h.store.read_current()[0]["retired"] == []
    assert not any(name.startswith(next(iter(old["contributions"].values()))["prefix"])
                   for name in h.container.data)
    assert h.inputs.committed_snapshots()


def test_legacy_retirement_metadata_requires_explicit_reset_not_unsafe_age_guessing():
    h = Harness()
    h.acquire()
    h.build("first")
    old = h.published()
    h.config["revision"] += 1
    h.build("second")
    root, etag = h.store.read_current()
    del root["retired"][0]["retiredAt"]
    h.store.commit_current(root, etag)
    with pytest.raises(ValueError, match="retirement timestamp"):
        h.build("cleanup")
    assert h.store.exists(old["manifest"])
    assert len(h.read()[1]) == 3
    h.builder.flush({"runId": "reset"})
    while not h.builder.step({"runId": "reset"})["done"]:
        pass
    assert h.read() == (None, [])
    assert h.inputs.committed_snapshots()


def test_reader_past_retirement_grace_fails_without_replaying_or_switching_generation():
    h = Harness()
    h.acquire()
    h.build("first")
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as read:
        h.acquire("one", "new-input")
        with patch("services.cost_details_projection.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            h.build("replacement")
            clock.now.return_value = start + timedelta(hours=24)
            h.build("cleanup")
        assert read.metadata.generation == "first"
        with pytest.raises(ValueError, match="page is missing"):
            list(read.batches())
        assert h.read()[0].generation == "replacement"
    # A missing current manifest is a bounded explicit failure, not empty data.
    del h.container.data[h.published()["manifest"]]
    with pytest.raises(RuntimeError, match="manifest is missing"):
        h.read()


def test_publication_retry_and_etag_conflict_preserve_a_single_atomic_generation():
    h = Harness()
    h.acquire()
    h.build("first")
    old = h.read()
    h.acquire("one", "new")
    request = {"runId": "replacement"}
    h.builder.resolve_plan(request)
    while h.store.get_json(h.builder._checkpoint("replacement"))["phase"] != "publish":
        h.builder.step(request)
    with patch.object(h.store, "commit_current", side_effect=RuntimeError("ETag conflict")):
        with pytest.raises(RuntimeError):
            h.builder.step(request)
    assert h.read() == old
    original = h.store.put_json
    interrupted = False

    def fail_checkpoint(name, value):
        nonlocal interrupted
        if name.endswith("checkpoint.json") and not interrupted:
            interrupted = True
            raise RuntimeError("Interrupted after pointer commit")
        original(name, value)

    with patch.object(h.store, "put_json", side_effect=fail_checkpoint):
        with pytest.raises(RuntimeError):
            h.builder.step(request)
    assert h.read()[0].generation == "replacement"
    h.builder.step(request)
    assert len(h.store.read_current()[0]["retired"]) == 1


def test_overlapping_publications_commit_the_same_immutable_manifest():
    h = Harness()
    h.acquire()
    request = {"runId": "overlap"}
    h.builder.resolve_plan(request)
    while h.store.read_checkpoint(h.builder._checkpoint("overlap"))["phase"] != "publish":
        h.builder.step(request)
    state = h.store.read_checkpoint(h.builder._checkpoint("overlap"))
    commit = h.store.commit_current

    def competing_attempt(winner, etag):
        def finish_both(contender, contender_etag):
            commit(winner, etag)
            commit(contender, contender_etag)

        with patch.object(h.store, "commit_current", side_effect=finish_both):
            with pytest.raises(HttpResponseError, match="ETag"):
                h.builder._publish(deepcopy(state))

    with patch("services.cost_details_projection.datetime") as clock:
        clock.now.side_effect = [
            datetime(2026, 11, 1, tzinfo=timezone.utc),
            datetime(2026, 11, 2, tzinfo=timezone.utc),
        ]
        with patch.object(h.store, "commit_current", side_effect=competing_attempt):
            h.builder._publish(deepcopy(state))
    root, _ = h.store.read_current()
    assert root["dataset"] == h.store.get_json(root["dataset"]["manifest"])
    h.builder._publish(deepcopy(state))
    assert len(h.read()[1]) == 3


@pytest.mark.parametrize("handoff", ["before-gc", "during-listing"])
def test_delayed_flush_never_deletes_successor_staging(handoff):
    h = Harness()
    h.acquire()
    orphan = "cost-details-projection/runs/abandoned/checkpoint.json"
    h.store.put_json(orphan, {"abandoned": True})
    h.container.modified[orphan] = datetime(2000, 1, 1, tzinfo=timezone.utc)
    flush_second = datetime(2026, 11, 1, tzinfo=timezone.utc)
    with patch("services.cost_details_projection.datetime") as clock:
        clock.now.return_value = flush_second.replace(microsecond=500000)
        h.builder.flush({"runId": "old-flush"})

    def start_successor():
        h.builder.resolve_plan({"runId": "successor"})
        h.builder.step({"runId": "successor"})
        for name in h.container.data:
            if name.startswith("cost-details-projection/runs/successor/"):
                h.container.modified[name] = flush_second

    if handoff == "before-gc":
        original = h.store.expire_staging_step

        def resume(*args, **kwargs):
            start_successor()
            return original(*args, **kwargs)

        target, method = h.store, "expire_staging_step"
    else:
        original = h.container.list_blobs

        def resume(*args, **kwargs):
            start_successor()
            return original(*args, **kwargs)

        target, method = h.container, "list_blobs"
    with patch.object(target, method, side_effect=resume):
        with pytest.raises(ValueError, match="Stale"):
            h.builder.step({"runId": "old-flush"})
    assert h.store.exists(h.builder._checkpoint("successor"))
    assert any(name.startswith("cost-details-projection/runs/successor/contributions/")
               and name.endswith(".parquet") for name in h.container.data)
    if handoff == "during-listing":
        assert not h.store.exists(orphan)
    assert h.build("successor")["status"] == "completed"
    assert len(h.read()[1]) == 3


def test_loader_rereads_pointer_only_when_entry_point_disappears_before_consumption():
    h = Harness()
    h.acquire()
    h.build("first")
    original = h.store.get_json
    changed = False

    def race(name):
        nonlocal changed
        if not changed and name == "cost-details-projection/runs/first/manifest.json":
            changed = True
            h.builder.flush({"runId": "flush"})
            while not h.builder.step({"runId": "flush"})["done"]:
                pass
            h.build("replacement")
        return original(name)

    with patch.object(h.store, "get_json", side_effect=race):
        assert h.read()[0].generation == "replacement"


def test_activity_batch_limits_work_and_keeps_each_successful_step_checkpointed():
    h = Harness()
    result = {"done": False, "phase": "reconcile", "complete": .1}
    with patch.object(h.builder, "_step", return_value=result) as step:
        with patch("services.cost_details_projection.monotonic", return_value=0):
            batched = h.builder.step_batch({"runId": "bounded"})
    assert batched["activitySteps"] == step.call_count == 16
    with patch.object(h.builder, "_step", return_value=result) as step:
        with patch("services.cost_details_projection.monotonic", side_effect=[0, 10, 21, 21]):
            batched = h.builder.step_batch({"runId": "bounded"})
    assert batched["activitySteps"] == step.call_count == 2
    assert batched["activitySeconds"] == 21


@pytest.mark.parametrize("phase,done", [("publish", False), ("cleanup", False), ("cleanup", True)])
def test_activity_batches_stop_at_publication_cleanup_and_completion_boundaries(phase, done):
    h = Harness()
    with patch.object(h.builder, "_step", return_value={"done": done, "phase": phase}) as step:
        result = h.builder.step_batch({"runId": "boundary"})
    assert step.call_count == result["activitySteps"] == 1


def test_interrupted_activity_batch_resumes_last_shard_checkpoint_without_double_accounting():
    h = Harness()
    h.acquire()
    request = {"runId": "retry"}
    h.builder.resolve_plan(request)
    original = h.builder._step
    calls = 0

    def interrupt(request, activity):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("Interrupted batch")
        return original(request, activity)

    with patch.object(h.builder, "_step", side_effect=interrupt):
        with pytest.raises(RuntimeError, match="Interrupted"):
            h.builder.step_batch(request)
    saved = h.store.get_json(h.builder._checkpoint("retry"))
    assert saved["building"]["rows"] == 3
    assert saved["building"]["pageCount"] == 1
    while not h.builder.step_batch(request)["done"]:
        pass
    assert len(h.read()[1]) == 3
    assert next(iter(h.published()["contributions"].values()))["pageCount"] == 1


def test_activity_batch_rechecks_ownership_before_advancing_another_step():
    h = Harness()
    h.acquire()
    request = {"runId": "fenced-batch"}
    h.builder.resolve_plan(request)
    original = h.builder._step

    def lose_owner(run_id):
        raise RuntimeError("Ownership lost")

    def relinquish(request, activity):
        result = original(request, activity)
        h.builder.check_owner = lose_owner
        return result

    with patch.object(h.builder, "_step", side_effect=relinquish):
        with pytest.raises(RuntimeError, match="Ownership lost"):
            h.builder.step_batch(request)
    saved = h.store.get_json(h.builder._checkpoint("fenced-batch"))
    assert saved["building"]["pageCount"] == 1
    assert h.read() == (None, [])


@pytest.fixture
def many_shards():
    h = Harness()
    h.acquire()
    root, etag = h.inputs.read_current()
    source = next(iter(root["snapshots"].values()))
    manifest = h.inputs.get_json(source["manifest"])
    original = h.inputs.get_json(manifest["pagePrefix"] + "00000000.json")["shards"][0]
    source.update(rows=60, shardCount=20)
    for page in range(5):
        shards = []
        for index in range(page * 4, (page + 1) * 4):
            name = source["prefix"] + f"parquet/repeated-{index}.parquet"
            h.inputs.put_parquet(name, h.container.data[original["blob"]])
            shards.append({**original, "blob": name})
        h.inputs.put_json(manifest["pagePrefix"] + f"{page:08d}.json", {"shards": shards})
    manifest.update(summary=source, pageCount=5)
    h.inputs.put_json(source["manifest"], manifest)
    h.inputs.commit_current(root, etag)
    return h


def test_batch_reuses_checkpoint_manifest_page_and_pin_only_within_activity(many_shards):
    h = many_shards
    request = {"runId": "cached"}
    h.builder.resolve_plan(request)
    with patch.object(h.inputs, "get_json", wraps=h.inputs.get_json) as reads, \
            patch.object(h.inputs, "pin_snapshot", wraps=h.inputs.pin_snapshot) as pins, \
            patch.object(h.store, "get_json", wraps=h.store.get_json) as checkpoints, \
            patch.object(h.store, "put_json", wraps=h.store.put_json) as writes:
        result = h.builder.step_batch(request)
        assert result["activitySteps"] == 16
        assert pins.call_count == 1
        assert reads.call_count == 5  # One manifest and four distinct pages.
        assert checkpoints.call_count == 1
        assert sum(call.args[0].endswith("checkpoint.json") for call in writes.call_args_list) == 16
        assert not h.container.leases
        reads.reset_mock()
        h.builder.step_batch(request)
        assert pins.call_count == 2
        assert checkpoints.call_count == 2
        assert reads.call_args_list[0].args[0].endswith("manifest.json")
    while not h.builder.step_batch(request)["done"]:
        pass
    assert len(h.read()[1]) == 60


def test_failed_checkpoint_discards_activity_cache_and_retries_persisted_position(many_shards):
    h = many_shards
    request = {"runId": "checkpoint-retry"}
    h.builder.resolve_plan(request)
    original = h.store.put_json
    checkpoints = 0

    def fail_second_checkpoint(name, value):
        nonlocal checkpoints
        if name.endswith("checkpoint.json"):
            checkpoints += 1
            if checkpoints == 2:
                raise RuntimeError("Checkpoint unavailable")
        original(name, value)

    with patch.object(h.store, "put_json", side_effect=fail_second_checkpoint):
        with pytest.raises(RuntimeError, match="Checkpoint unavailable"):
            h.builder.step_batch(request)
    assert not h.container.leases
    assert h.store.get_json(h.builder._checkpoint(request["runId"]))["building"]["pageCount"] == 1
    while not h.builder.step_batch(request)["done"]:
        pass
    metadata, rows = h.read()
    assert len(rows) == 60
    assert next(iter(h.published()["contributions"].values()))["pageCount"] == 20


def test_batch_switches_input_pins_and_releases_them_on_missing_metadata():
    h = Harness()
    h.acquire()
    h.acquire("two", "second-input")
    original = h.inputs.pin_snapshot
    acquired = []

    @contextmanager
    def pin_one(manifest):
        assert not h.container.leases
        acquired.append(manifest)
        with original(manifest) as pin:
            yield pin

    with patch.object(h.inputs, "pin_snapshot", side_effect=pin_one):
        h.build("two-inputs")
    assert len(acquired) == 2
    assert not h.container.leases
    old = h.read()
    h.acquire("one", "replacement")
    root, _ = h.inputs.read_current()
    source = root["snapshots"]["one/2026-11"]
    manifest = h.inputs.get_json(source["manifest"])
    del h.container.data[manifest["pagePrefix"] + "00000000.json"]
    with pytest.raises(ValueError, match="missing"):
        h.build("missing-page")
    assert not h.container.leases
    assert h.read() == old


@pytest.mark.parametrize("failure", ["lease", "generation"])
def test_cached_activity_still_detects_lost_lease_and_changed_generation(many_shards, failure):
    h = many_shards
    request = {"runId": "lost-protection"}
    h.builder.resolve_plan(request)
    original = h.builder._step

    def lose_protection(request, activity):
        result = original(request, activity)
        if failure == "lease":
            for lease in h.container.leases.values():
                lease.active = False
        else:
            root, etag = h.store.read_current()
            root["generation"] = "new-owner"
            h.store.commit_current(root, etag)
        return result

    with patch.object(h.builder, "_step", side_effect=lose_protection), \
            patch("storage.cost_details_store.monotonic", side_effect=count(0, 16)):
        with pytest.raises((RuntimeError, ValueError), match="lease lost|Stale projection"):
            h.builder.step_batch(request)
    assert not h.container.leases
    assert h.store.get_json(h.builder._checkpoint(request["runId"]))["building"]["pageCount"] == 1
    assert h.read() == (None, [])


def test_default_owner_reuses_dispatcher_client_but_rereads_both_claims():
    from services.data_collection.dispatcher import DataCollectionDispatcher, OperationOwnershipError

    state = SimpleNamespace(
        get=lambda pipeline: {"activeInstanceId": "owner"},
        get_operation=lambda gate: {"pipeline": "cost_details_projection", "activeInstanceId": "owner"},
    )
    dispatcher = DataCollectionDispatcher(state_store=state)
    with patch("services.data_collection.dispatcher.DataCollectionDispatcher", return_value=dispatcher) as factory:
        builder = CostDetailsProjectionPipeline(CostDetailsProjectionStore(), CostDetailsReader())
        with patch.object(state, "get", wraps=state.get) as pipeline_claim, \
                patch.object(state, "get_operation", wraps=state.get_operation) as gate_claim:
            builder.check_owner("owner")
            builder.check_owner("owner")
            assert factory.call_count == 1
            assert pipeline_claim.call_count == gate_claim.call_count == 2
            gate_claim.return_value = {"pipeline": "cost_details", "activeInstanceId": "other"}
            with pytest.raises(OperationOwnershipError, match="shared operation gate"):
                builder.check_owner("owner")


def test_projection_consumes_only_service_contract_with_unrelated_input_layout():
    batch = pa.RecordBatch.from_pydict(evidence())

    class MemoryReader(CostDetailsReader):
        snapshots = {"logical-month": {
            "identity": "memory-v1", "generation": "memory-v1", "sourceId": "memory",
            "scope": "/synthetic/billing-source", "month": "2026-11",
            "start": "2026-11-01", "end": "2026-11-30", "rows": 3,
        }}

        def capture(self):
            return CostDetailsInputs(self.snapshots, {"revision": 0, "sources": []})

        @contextmanager
        def open(self):
            yield self

        @contextmanager
        def step(self, snapshot, cursor=None):
            assert snapshot == self.snapshots["logical-month"]
            if cursor is None:
                yield SimpleNamespace(complete=False, schema=None, cursor="data", progress=0)
            elif cursor == "data":
                yield SimpleNamespace(
                    complete=False, schema=batch.schema, cursor="finished", progress=1,
                    batches=lambda columns: iter([batch.select(columns)]), renew=lambda: None,
                )
            else:
                assert cursor == "finished"
                yield SimpleNamespace(complete=True)

    h = Harness()
    reader = MemoryReader()
    h.builder = CostDetailsProjectionPipeline(h.store, reader, check_owner=lambda run_id: None)
    assert h.build("memory-input")["status"] == "completed"
    metadata, rows = h.read()
    assert len(rows) == 3
    assert rows[0]["ResourceId"] == "/subscriptions/a/vm"
    assert h.published()["inputs"] == reader.snapshots
    assert metadata.snapshots[0].source_generation == "memory-v1"
    assert h.build("reuse-memory")["status"] == "no_work"
    reader.snapshots = {}
    assert h.build("remove-memory")["status"] == "completed"
    assert h.read()[1] == []


def test_original_checkpoint_resumes_through_storage_cursor_translation(many_shards):
    h = many_shards
    request = {"runId": "legacy-checkpoint"}
    h.builder.resolve_plan(request)
    h.builder.step(request)
    state = h.store.get_json(h.builder._checkpoint(request["runId"]))
    del state["inputCursor"]
    state.update(sourcePage=0, sourceShard=1, inputShards=1)
    h.store.put_json(h.builder._checkpoint(request["runId"]), state)
    writes = len([name for name in h.container.writes if name.endswith(".parquet")])
    while not h.builder.step_batch(request)["done"]:
        pass
    assert len(h.read()[1]) == 60
    assert len([name for name in h.container.writes if name.endswith(".parquet")]) - writes == 19


def test_projection_still_rejects_output_row_loss_through_reader_boundary():
    h = Harness()
    h.acquire()
    h.build("old")
    old = h.read()
    h.acquire("one", "replacement")
    with patch("services.cost_details_projection.project_batch",
               side_effect=lambda batch, columns: project_batch(batch, columns).slice(0, 0)):
        with pytest.raises(ValueError, match="lost source rows"):
            h.build("filtered")
    assert h.read() == old


@pytest.mark.parametrize("categories,expected", [
    (["Storage", "Virtual Machines", None], [1]),
    (["virtual machines", "Virtual Machines ", "Virtual Machines"], [2]),
    ([None, None, None], []),
])
def test_vm_category_selection_is_exact_null_safe_and_source_only(categories, expected):
    batch = pa.RecordBatch.from_pydict(evidence(MeterCategory=categories))
    columns = resolve_columns(batch.schema.names)
    projected = project_batch(batch, columns).filter(vm_row_mask(batch, columns))
    assert "MeterCategory" not in projected.schema.names
    assert projected.column("CostInBillingCurrency").to_pylist() == [evidence()["Cost"][index] for index in expected]


def test_vm_filter_keeps_source_accounting_provenance_and_selected_evidence():
    h = Harness()
    h.acquire(values=evidence(MeterCategory=["Storage", "", "Virtual Machines"]))
    assert h.build("selected")["status"] == "completed"
    metadata, rows = h.read()
    assert len(rows) == 1
    assert rows[0]["Quantity"] == -1e-11
    assert rows[0]["CostInBillingCurrency"] == 1e-13
    assert rows[0]["Tags"] == evidence()["Tags"][2]
    assert "MeterCategory" not in rows[0]
    assert metadata.snapshots[0].input_row_count == 3
    assert metadata.snapshots[0].row_count == 1
    assert h.builder.status({})["rowCount"] == 1
    assert h.build("unchanged-selected")["status"] == "no_work"


def test_no_matching_vm_rows_publishes_zero_files_with_coverage_and_replaces_old_rows():
    h = Harness()
    h.acquire()
    h.build("old")
    h.acquire("one", "no-vms", evidence(MeterCategory=["Storage", "", "Networking"]))
    assert h.build("selected-empty")["status"] == "completed"
    metadata, rows = h.read()
    contribution = h.published()["contributions"]["one/2026-11"]
    assert rows == []
    assert contribution["rows"] == contribution["pageCount"] == contribution["parquetBytes"] == 0
    assert contribution["input"]["rows"] == 3
    assert metadata.snapshots[0].end == date(2026, 11, 30)
    assert not any(name.startswith(contribution["prefix"]) for name in h.container.data)
    assert h.build("still-selected-empty")["status"] == "no_work"


@pytest.mark.parametrize("damage", ["missing-selector", "invalid-excluded-row"])
def test_filter_does_not_hide_missing_columns_or_invalid_source_values(damage):
    h = Harness()
    h.acquire()
    h.build("good")
    old = h.read()
    values = evidence(MeterCategory=["Storage"] * 3)
    if damage == "missing-selector":
        del values["MeterCategory"]
    else:
        values["Cost"] = [None] * 3
    h.acquire("one", "bad", values)
    with pytest.raises(ValueError, match="required"):
        h.build("bad-filter-input")
    assert h.read() == old


def test_previous_unfiltered_version_rebuilds_and_stale_checkpoints_cannot_mix_rules():
    h = Harness()
    h.acquire()
    h.build("published")
    root, etag = h.store.read_current()
    previous_prefix = root["dataset"]["contributions"]["one/2026-11"]["prefix"]
    root["dataset"].update(schemaVersion=1, transformVersion=1)
    h.store.put_json(root["dataset"]["manifest"], root["dataset"])
    h.store.commit_current(root, etag)
    assert h.builder.status({})["schemaVersion"] == 1
    with pytest.raises(ValueError, match="refresh the projection"):
        h.read()
    assert h.build("current-rules")["status"] == "completed"
    current, _ = h.read()
    assert h.published()["schemaVersion"] == h.published()["transformVersion"] == TRANSFORM_VERSION
    assert h.published()["contributions"]["one/2026-11"]["prefix"] != previous_prefix
    request = {"runId": "old-checkpoint"}
    h.builder.resolve_plan(request)
    state = h.store.get_json(h.builder._checkpoint(request["runId"]))
    del state["schemaVersion"]
    del state["transformVersion"]
    h.store.put_json(h.builder._checkpoint(request["runId"]), state)
    with pytest.raises(ValueError, match="different rules"):
        h.builder.step_batch(request)
    assert h.read()[0] == current
