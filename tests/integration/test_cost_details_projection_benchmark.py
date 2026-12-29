"""Opt-in isolated, disk-backed broad-access builder/loader measurement."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError

from services.cost_details_projection import CostDetailsProjectionPipeline
from services.cost_details_projection_loader import CostDetailsProjectionLoader
from services.cost_details_reader import CostDetailsReader
from storage.cost_details_projection_store import CostDetailsProjectionStore
from storage.cost_details_store import SCHEMA_VERSION, CostDetailsStore
from tests.integration.test_cost_details_benchmark import _peak_mib
from tests.storage._fake_blob import FakeBlob, FakeContainer, FakeLease, FakePages


class FileContainer(FakeContainer):
    def __init__(self, directory):
        super().__init__()
        self.directory = Path(directory)
        self.requests = 0

    def get_blob_client(self, name):
        return FileBlob(self, name)

    def list_blobs(self, *, name_starts_with, **kwargs):
        self.requests += 1
        return FakePages([
            SimpleNamespace(name=str(path.relative_to(self.directory)).replace("\\", "/"),
                            last_modified=datetime.now(timezone.utc))
            for path in self.directory.rglob("*") if path.is_file()
            and str(path.relative_to(self.directory)).replace("\\", "/").startswith(name_starts_with)
        ])


class FileBlob(FakeBlob):
    @property
    def path(self):
        return self.container.directory.joinpath(*self.name.split("/"))

    def exists(self):
        self.container.requests += 1
        return self.path.is_file()

    def get_blob_properties(self):
        self.container.requests += 1
        if not self.path.is_file():
            raise ResourceNotFoundError("Missing benchmark blob.")
        return SimpleNamespace(size=self.path.stat().st_size, etag="immutable")

    def upload_blob(self, data, *, overwrite=False, **options):
        self.container.requests += 1
        if self.path.is_file() and not overwrite:
            raise ResourceExistsError("Benchmark blob exists.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(data)

    def stage_block(self, block_id, data, *, length):
        self.container.requests += 1
        assert len(data) == length
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.with_name(self.path.name + "." + block_id + ".block").write_bytes(data)

    def commit_block_list(self, blocks, **options):
        self.container.requests += 1
        with self.path.open("wb") as target:
            for block in blocks:
                part = self.path.with_name(self.path.name + "." + block + ".block")
                with part.open("rb") as source:
                    shutil.copyfileobj(source, target, length=2 * 1024**2)
                part.unlink()

    def download_blob(self, *, offset=0, length=None, **options):
        self.container.requests += 1
        if not self.path.is_file():
            raise ResourceNotFoundError("Missing benchmark blob.")
        properties = SimpleNamespace(size=self.path.stat().st_size, etag="immutable")
        with self.path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(-1 if length is None else length)
        self.container.reads += 1
        self.container.downloaded += len(data)
        return SimpleNamespace(readall=lambda: data, properties=properties)

    def delete_blob(self, lease=None):
        self.container.requests += 1
        self.path.unlink()
        self.container.leases.pop(self.name, None)

    def acquire_lease(self, lease_duration):
        self.container.requests += 1
        if not self.path.is_file():
            raise ResourceNotFoundError("Missing benchmark manifest.")
        lease = FileLease(self)
        self.container.leases[self.name] = lease
        return lease


class FileLease(FakeLease):
    def renew(self):
        self.blob.container.requests += 1
        super().renew()

    def release(self):
        self.blob.container.requests += 1
        super().release()


def _fixture(directory, *, sparse=False):
    from datetime import date

    inputs = CostDetailsStore()
    inputs._cached_container = FileContainer(directory)
    snapshots = {}
    for source in range(3):
        for month in (10, 11):
            key = f"source-{source}/2026-{month}"
            prefix = f"cost-details/runs/synthetic/{key}/"
            shards = []
            for shard_index in range(4):
                count = 50_000
                index = range(shard_index * count, (shard_index + 1) * count)
                table = pa.table({
                    "Date": pa.array([date(2026, month, 1 + row % 28) for row in index], type=pa.date32()),
                    "ResourceId": [f"/SUBSCRIPTIONS/SUB-{row % 1000}/resourceGroups/rg/providers/"
                                   f"Microsoft.Compute/virtualMachines/vm-{source}-{row % 100000}" for row in index],
                    "Quantity": [float(row % 25) for row in index],
                    "UnitOfMeasure": ["1 Hour"] * count,
                    "CostInBillingCurrency": [(-1 if row % 13 == 0 else 1) * (row % 997) / 1234 for row in index],
                    "BillingCurrency": ["USD" if row % 2 else "EUR" for row in index],
                    "PricingModel": [["OnDemand", "Reservation", "SavingsPlan", "Spot"][row % 4] for row in index],
                    "Term": ["1Year"] * count,
                    "ChargeType": ["Usage"] * count,
                    "MeterCategory": [
                        "Virtual Machines" if not sparse or row % 17 == 0 else "Storage" for row in index
                    ],
                    "AdditionalInfo": ['{"UsageType":"ComputeHR","VMName":"vm-%d","padding":"%s"}'
                                       % (row, "evidence" * 24) for row in index],
                    "Tags": ['{"aks-managed-poolName":"pool-%d","padding":"%s"}'
                             % (row % 100, "tags" * 32) for row in index],
                })
                buffer = io.BytesIO()
                pq.write_table(table, buffer, compression="snappy", row_group_size=8192)
                name = prefix + f"parquet/{shard_index}.parquet"
                inputs.put_parquet_file(name, buffer)
                shards.append({"blob": name, "rows": count, "bytes": buffer.tell(),
                               "start": f"2026-{month}-01", "end": f"2026-{month}-28"})
            summary = {
                "key": key, "generation": "synthetic", "sourceId": f"source-{source}",
                "scope": f"/providers/Microsoft.Billing/billingAccounts/source-{source}",
                "month": f"2026-{month}", "start": f"2026-{month}-01", "end": f"2026-{month}-28",
                "rows": 200_000, "shardCount": 4, "prefix": prefix,
                "manifest": prefix + "manifest.json", "metric": "AmortizedCost",
            }
            inputs.put_json(prefix + "manifests/00000000.json", {"shards": shards})
            inputs.put_json(summary["manifest"], {
                "schemaVersion": SCHEMA_VERSION, "metric": "AmortizedCost", "summary": summary,
                "pagePrefix": prefix + "manifests/", "pageCount": 1,
            })
            snapshots[key] = summary
    inputs.commit_current({"schemaVersion": SCHEMA_VERSION, "metric": "AmortizedCost", "snapshots": snapshots}, None)


def _measure(directory):
    from datetime import date

    container = FileContainer(directory)
    inputs, store = CostDetailsStore(), CostDetailsProjectionStore()
    inputs._cached_container = store._cached_container = container
    reader = CostDetailsReader(inputs, configuration=SimpleNamespace(get=lambda: {"revision": 0, "sources": []}))
    builder = CostDetailsProjectionPipeline(store, reader, check_owner=lambda run_id: None)
    started = time.perf_counter()
    builder.resolve_plan({"runId": "benchmark"})
    steps = 0
    activities = 0
    while True:
        result = builder.step_batch({"runId": "benchmark"})
        steps += result["activitySteps"]
        activities += 1
        if result["done"]:
            break
    build_seconds = time.perf_counter() - started
    assert result["status"] == "completed"
    build_requests = container.requests
    build_downloads = container.reads
    container.reads = container.downloaded = container.requests = 0
    started = time.perf_counter()
    rows = 0
    with CostDetailsProjectionLoader(store).open(date(2026, 10, 1), date(2026, 11, 30)) as read:
        for batch in read.batches():
            assert batch.records.num_rows <= 8192
            assert batch.snapshot.source_generation == "synthetic"
            rows += batch.records.num_rows
        metadata = read.metadata
        assert metadata is not None and len(metadata.snapshots) == 6
        assert sum(snapshot.row_count for snapshot in metadata.snapshots) == rows
    return {
        "rows": rows, "sources": 3, "months": 2, "subscriptions": 1000,
        "buildSeconds": round(build_seconds, 3), "buildRowsPerSecond": round(rows / build_seconds),
        "loadSeconds": round(time.perf_counter() - started, 3), "steps": steps,
        "activities": activities,
        "buildBlobRequests": build_requests, "buildDownloadRequests": build_downloads,
        "downloadRequests": container.reads, "downloadBytes": container.downloaded,
        "blobRequests": container.requests,
        "peakMiB": round(_peak_mib(), 1),
    }


@pytest.mark.parametrize("sparse,expected_rows", [(False, 1_200_000), (True, 70_590)])
def test_broad_access_projection_throughput_and_peak_memory(tmp_path, sparse, expected_rows):
    if os.getenv("COST_DETAILS_PROJECTION_BENCHMARK") != "1":
        pytest.skip("Set COST_DETAILS_PROJECTION_BENCHMARK=1 for the isolated disk benchmark.")
    _fixture(tmp_path, sparse=sparse)
    root = Path(__file__).resolve().parents[2]
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path)], cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)}, capture_output=True, text=True, timeout=180,
    )
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    print(json.dumps(result, sort_keys=True))
    assert result["rows"] == expected_rows
    assert result["buildSeconds"] <= 60
    assert result["loadSeconds"] <= 15
    assert result["peakMiB"] <= 512
    assert result["downloadRequests"] <= 100
    assert result["blobRequests"] <= 100
    assert result["buildBlobRequests"] <= 300
    assert result["activities"] < result["steps"]


if __name__ == "__main__":
    print(json.dumps(_measure(sys.argv[1])))
