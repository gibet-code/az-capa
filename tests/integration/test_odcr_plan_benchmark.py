"""Opt-in synthetic API/report benchmark; file transport only, never Azure.

Run: $env:ODCR_PLAN_BENCHMARK="1"; python -m pytest -q -s tests\\integration\\test_odcr_plan_benchmark.py
Results go to the ignored artifacts\\odcr-plan-benchmark directory;
ODCR_PLAN_BENCHMARK_RESULTS selects another one.
Set ODCR_PLAN_BENCHMARK_CORRECTNESS_ONLY=1 as well to run just the focused cases,
without repeating the twenty performance samples.

Reusable isolated browser fixture:
  python tests\\integration\\test_odcr_plan_benchmark.py --fixture .odcr-plan-browser-fixture
Worker (PYTHONPATH must contain the repository root):
  python tests\\integration\\test_odcr_plan_benchmark.py --child FIXTURE complete 0 UNIQUE_RESPONSE ""
The worker prints metrics JSON and writes the full successful API body to UNIQUE_RESPONSE.
The last argument optionally names a filesystem start barrier. Remove the exact
fixture directory after all dependent browser requests have completed.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import date, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from azure.core.exceptions import HttpResponseError

from services.cost_details_projection_schema import (
    NATIVE_SCHEMA, SCHEMA_VERSION, TRANSFORM_VERSION, extract_evidence,
)
from storage.cost_details_projection_store import CostDetailsProjectionStore
from tests.functions.test_odcr_coverage_bp import Dimensions
from tests.integration.test_cost_details_benchmark import _peak_mib
from tests.integration.test_cost_details_projection_benchmark import FileBlob, FileContainer, FileLease

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "artifacts" / "odcr-plan-benchmark"
START = date(2026, 10, 16)
END = date(2026, 11, 14)
SUBSCRIPTIONS = tuple(f"sub-{index:04d}" for index in range(1000))


class LockedFileContainer(FileContainer):
    """Cross-process exclusive leases (the reused file double has no exclusion)."""

    def get_blob_client(self, name):
        return LockedFileBlob(self, name)


class LockedFileBlob(FileBlob):
    def acquire_lease(self, lease_duration):
        self.get_blob_properties()
        self.container.requests += 1
        lock = self.container.directory / (hashlib.sha256(self.name.encode()).hexdigest() + ".lock")
        try:
            with lock.open("x"):
                pass
        except FileExistsError:
            error = HttpResponseError("Synthetic generation reader is busy.")
            error.error_code = "LeaseAlreadyPresent"
            raise error
        lease = LockedFileLease(self)
        lease.lock = lock
        self.container.leases[self.name] = lease
        return lease


class LockedFileLease(FileLease):
    def release(self):
        super().release()
        self.lock.unlink()


def _inventory(index, node_group):
    subscription = SUBSCRIPTIONS[index]
    return {
        "id": f"/subscriptions/{subscription}/resourcegroups/clusters/providers/"
              "microsoft.containerservice/managedclusters/cluster",
        "name": "system", "clusterName": "cluster", "subscriptionId": subscription,
        "subscriptionName": f"Synthetic {index}", "nodeResourceGroup": node_group,
        "resourceGroup": "clusters", "location": "eastus", "logicalZones": ["1"],
        "vmSize": "Standard_D2s_v5", "poolConfiguration": {"count": 10, "vmSize": "Standard_D2s_v5"},
    }


def _fixture(directory):
    """Only setup knows projection layout; consumers below instantiate the public loader."""
    store = CostDetailsProjectionStore()
    store._cached_container = LockedFileContainer(directory)
    contributions = {}
    shards_total = rows_total = 0
    for source in range(3):
        for month in ("2026-10", "2026-11"):
            first = START if month.endswith("10") else date(2026, 11, 1)
            last = date(2026, 10, 31) if month.endswith("10") else END
            prefix = f"cost-details-projection/runs/synthetic/contributions/source-{source}/{month}/"
            indices = [index for index in range(source * 100_000, (source + 1) * 100_000)
                       if first <= START + timedelta(days=(index // 1000) % 30) <= last]
            shards = []
            for offset in range(0, len(indices), 12_500):
                identities = indices[offset:offset + 12_500]
                records = []
                for index in identities:
                    for fragment in range(4):
                        records.append({
                            "Date": START + timedelta(days=(index // 1000) % 30),
                            "ResourceId": f"/subscriptions/{SUBSCRIPTIONS[index % 1000]}/resourcegroups/nodes/"
                                          f"providers/microsoft.compute/virtualmachinescalesets/replaced-{index}",
                            "Quantity": 1.0, "UnitOfMeasure": "1 Hour",
                            "CostInBillingCurrency": 0.25,
                            "BillingCurrency": "EUR" if fragment % 2 else "USD",
                            "PricingModel": ("OnDemand", "Reservation", "SavingsPlan", "Spot")[fragment],
                            "Term": "3Years" if fragment == 2 else "1Year", "ChargeType": "Usage",
                            "AdditionalInfo": json.dumps({"VMName": f"billed-{index}"}),
                            "Tags": '{"aks-managed-poolName":"system","aks-managed-cluster-name":"cluster",'
                                    '"aks-managed-cluster-rg":"clusters"}',
                        })
                table = pa.Table.from_batches([
                    extract_evidence(pa.RecordBatch.from_pylist(records, schema=NATIVE_SCHEMA)),
                ])
                name = prefix + f"parquet/{len(shards):08d}.parquet"
                path = directory.joinpath(*name.split("/"))
                path.parent.mkdir(parents=True, exist_ok=True)
                pq.write_table(table, path, compression="snappy", row_group_size=8192)
                shards.append({"blob": name, "rows": len(records), "bytes": path.stat().st_size,
                               "start": first.isoformat(), "end": last.isoformat()})
            count = len(indices) * 4
            key = f"source-{source}/{month}"
            store.put_json(prefix + "pages/00000000.json", {"shards": shards})
            contributions[key] = {
                "input": {
                    "sourceId": f"source-{source}", "scope": f"/synthetic-private-billing/source-{source}",
                    "generation": "synthetic-input", "month": month,
                    "start": first.isoformat(), "end": last.isoformat(), "rows": count,
                    "updatedAt": "2026-11-16T00:00:00+00:00",
                },
                "rows": count, "pageCount": 1, "prefix": prefix,
            }
            rows_total += count
            shards_total += len(shards)
    dataset = {
        "schemaVersion": SCHEMA_VERSION, "transformVersion": TRANSFORM_VERSION,
        "metric": "AmortizedCost", "generation": "synthetic-complete",
        "updatedAt": "2026-11-16T00:00:00+00:00",
        "manifest": "cost-details-projection/runs/synthetic/manifest.json",
        "sourceSettings": {"revision": 1, "sources": [
            {"sourceId": f"source-{source}"} for source in range(3)
        ]}, "contributions": contributions,
    }
    for scenario in ("complete", "partial", "unmatched", "zero-match", "empty", "unavailable", "broken"):
        variant = json.loads(json.dumps(dataset))
        variant["generation"] = "synthetic-" + scenario
        variant["manifest"] = f"cost-details-projection/runs/{scenario}/manifest.json"
        if scenario == "partial":
            variant["sourceSettings"]["sources"].append({"sourceId": "source-missing"})
        if scenario == "empty":
            variant["contributions"] = {}
        if scenario in ("zero-match", "broken"):
            for key, contribution in variant["contributions"].items():
                contribution["prefix"] = f"cost-details-projection/runs/{scenario}/{key}/"
                if scenario == "zero-match":
                    contribution.update(rows=0, pageCount=0)
                else:
                    store.put_json(contribution["prefix"] + "pages/00000000.json", {"shards": [{
                        "blob": "deliberately-missing.parquet", "rows": 1,
                        "start": START.isoformat(), "end": END.isoformat(),
                    }]})
        store.put_json(variant["manifest"], variant)
        store.put_json(f"scenario-{scenario}.json", {
            "dataset": None if scenario == "unavailable" else variant,
        })
    assert rows_total == 1_200_000
    return {
        "projectedRows": rows_total, "subscriptions": 1000, "billedResourceIdentities": 300_000,
        "canonicalResources": 1000, "distinctBilledIdentities": 300_000,
        "resourceDayInstancePairs": 300_000, "pricingFragmentsPerIdentity": 4,
        "dailyDistinctInstancesPerPool": 10, "sources": 3, "months": 2, "days": 30,
        "start": START.isoformat(), "end": END.isoformat(), "parquetShards": shards_total,
        "parquetBytes": sum(path.stat().st_size for path in directory.rglob("*.parquet")),
    }


def _validate(body, scenario, restricted):
    expected_count = 1 if restricted else 1000
    assert body["count"] == expected_count
    assert len(body["value"]) == len(body["details"]) == expected_count
    metadata = body["metadata"]
    assert metadata["businessContext"]["fields"] == {"environment": "Environment"}
    expected_state = "unavailable" if scenario in ("empty", "unavailable") else (
        "partial" if scenario == "partial" else "complete"
    )
    assert metadata["coverage"]["state"] == expected_state
    assert metadata["projectionState"] == {
        "empty": "empty", "unavailable": "unavailable",
    }.get(scenario, "available")
    if expected_state != "unavailable":
        assert metadata["window"] == {"start": START.isoformat(), "end": END.isoformat(), "days": 30}
    for row in body["value"]:
        assert len(row["odcrRequirements"]) == 9
        if restricted:
            assert row["subscriptionId"] == SUBSCRIPTIONS[0]
        period = row["period"]
        details = body["details"][row["id"]]
        active = scenario in ("complete", "partial")
        assert period["observationCount"] == (1200 if active else 0)
        assert period["hours"]["value"] == (1200 if active else 0 if scenario in ("unmatched", "zero-match") else None)
        assert period["hours"]["state"] == expected_state
        assert period["costs"] == ([{"currency": "EUR", "amount": 150.0},
                                    {"currency": "USD", "amount": 150.0}] if active else [])
        assert len(details["daily"]) == (0 if expected_state == "unavailable" else 30)
        if active:
            assert sum(day["hours"]["value"] for day in details["daily"]) == 1200
            assert sum(bucket["hours"]["value"] or 0 for bucket in details["pricingMix"]) == 1200
            for day in details["daily"]:
                assert day["hours"]["value"] == 40
                assert day["distinctInstances"] == {"state": "complete", "value": 10, "reason": None}
            buckets = {bucket["bucket"]: bucket for bucket in details["pricingMix"]}
            for name in ("PAYG", "RI 1y", "SP 3y", "Spot"):
                assert buckets[name]["hours"]["value"] == 300
                assert buckets[name]["percentage"] == 25
            for name in ("RI 3y", "SP 1y", "Unknown"):
                assert buckets[name]["hours"]["value"] == (None if scenario == "partial" else 0)
                assert buckets[name]["hours"]["state"] == (
                    "unavailable" if scenario == "partial" else "complete"
                )
        elif scenario in ("unmatched", "zero-match"):
            assert all(day["hours"]["value"] == 0 and day["distinctInstances"]["value"] == 0
                       for day in details["daily"])


def _measure(directory, scenario, restricted=False, payload=None, barrier=None):
    from core.app_scope import ConfiguredAppScope, MODE_ALL, ResolvedAppScope
    from functions.odcr_plan_bp import odcr_plan

    container = LockedFileContainer(directory)
    scenario_root = json.loads((directory / f"scenario-{scenario}.json").read_bytes())
    # Each child uses its own pointer; immutable generation and file leases are shared.
    original_download = LockedFileBlob.download_blob

    def download(blob, **kwargs):
        if blob.name == "cost-details-projection/current.json":
            raw = json.dumps(scenario_root).encode()
            blob.container.requests += 1
            blob.container.reads += 1
            blob.container.downloaded += len(raw)
            return SimpleNamespace(readall=lambda: raw, properties=SimpleNamespace(etag="immutable"))
        return original_download(blob, **kwargs)

    arg_calls = []
    arg_bytes = []
    # Every billing row then misses all current pools, the worst ownership lookup.
    node_group = "current-nodes" if scenario == "unmatched" else "nodes"

    def graph(query, token, *, subscription_ids):
        assert token == ("restricted" if restricted else "all-access")
        assert subscription_ids == SUBSCRIPTIONS
        arg_calls.append(query)
        if "'microsoft.containerservice/managedclusters'" in query:
            rows = [_inventory(index, node_group) for index in (range(1) if restricted else range(1000))]
        elif "'microsoft.compute/virtualmachinescalesets'" in query:
            rows = [{
                "id": f"/subscriptions/{SUBSCRIPTIONS[index]}/resourcegroups/{node_group}/providers/"
                      "microsoft.compute/virtualmachinescalesets/current-model",
                "name": "current-model", "subscriptionId": SUBSCRIPTIONS[index],
                "resourceGroup": node_group, "poolName": "system", "modelConfiguration": {},
            } for index in (range(1) if restricted else range(1000))]
        else:
            rows = []
        arg_bytes.append(len(json.dumps(rows).encode()))
        return rows

    scope = ResolvedAppScope(ConfiguredAppScope(MODE_ALL, (), ("eastus",)), SUBSCRIPTIONS)
    spool = directory / "spool"
    spool.mkdir(exist_ok=True)
    tempfile.tempdir = str(spool)
    with ExitStack() as stack:
        for target, options in [
            ("functions.odcr_plan_bp.authorization.require_user", {}),
            ("functions.odcr_plan_bp.identity.for_user_action", {"return_value": SimpleNamespace(
                get_token=lambda: "restricted" if restricted else "all-access", source="synthetic")}),
            ("functions.odcr_plan_bp.identity.for_backend_operation", {}),
            ("functions.odcr_plan_bp.resolve_app_scope", {"return_value": scope}),
            ("functions.odcr_plan_bp.request_dimensions.open_current_view", {"return_value": Dimensions()}),
            ("services.odcr_plan_inventory.run_graph_query", {"side_effect": graph}),
            ("services.compute_skus.pipeline.enrich_vm_rows", {"side_effect": lambda rows: rows}),
            ("services.zone_mapping.pipeline.get_mappings", {"return_value": {}}),
            ("storage.cost_details_projection_store.CostDetailsProjectionStore.container",
             {"return_value": container}),
            ("socket.socket.connect", {"side_effect": AssertionError("Network forbidden in synthetic benchmark")}),
        ]:
            stack.enter_context(patch(target, **options))
        stack.enter_context(patch.object(LockedFileBlob, "download_blob", download))
        if barrier:
            barrier_path = Path(barrier)
            barrier_path.with_name(barrier_path.name + f".{os.getpid()}.ready").write_text("ready")
            deadline = time.monotonic() + 30
            while not barrier_path.exists():
                if time.monotonic() > deadline:
                    raise TimeoutError("Concurrent benchmark start barrier timed out")
                time.sleep(0.01)
        started = time.perf_counter()
        response = odcr_plan(SimpleNamespace(
            method="POST", url="http://synthetic.invalid/api/odcr/plan", get_json=lambda: {},
        ))
        raw = response.get_body()
        elapsed = time.perf_counter() - started
        peak = _peak_mib()
    result = {
        "scenario": scenario, "restricted": restricted, "status": response.status_code,
        "apiSeconds": elapsed, "serverTiming": response.headers.get("Server-Timing"),
        "responseBytes": len(raw), "peakMiB": peak, "pid": os.getpid(),
        "transport": {
            "projection": {"requests": container.requests, "downloads": container.reads,
                           "downloadBytes": container.downloaded},
            "arg": {"requests": len(arg_calls), "responseBytes": sum(arg_bytes)},
            "referenceScopeIdentity": {"kind": "in-process synthetic values; no transport", "requests": 0, "bytes": 0},
        },
    }
    stages = {
        part.split(";dur=")[0].strip(): float(part.split(";dur=")[1]) / 1000
        for part in result["serverTiming"].split(",")
    } if result["serverTiming"] else {}
    result["stagesSeconds"] = stages
    result["summedMeasuredStagesSeconds"] = sum(
        value for name, value in stages.items() if name != "total"
    )
    body = json.loads(raw)
    if response.status_code != 200:
        result.update(outcome="error", error=body)
        return result
    _validate(body, scenario, restricted)
    assert len(arg_calls) == 5
    result["verifiedOutput"] = {
        "canonicalResources": body["count"],
        "matchedRows": sum(row["period"]["observationCount"] for row in body["value"]),
        "resourceDayInstancePairs": sum(
            day["distinctInstances"]["value"] or 0
            for detail in body["details"].values() for day in detail["daily"]
        ),
        "coverage": body["metadata"]["coverage"]["state"],
    }
    assert all(value not in raw for value in (
        b"synthetic-private-billing", b"cost-details-projection/", b"replaced-", b'"VMName"',
    ))
    result["outcome"] = "success"
    if payload:
        Path(payload).write_bytes(raw)
    return result


def _child(directory, scenario="complete", *, restricted=False, payload=None, barrier=None):
    command = [sys.executable, str(Path(__file__).resolve()), "--child", str(directory), scenario]
    command += ["1" if restricted else "0", str(payload or ""), str(barrier or "")]
    started = time.perf_counter()
    try:
        process = subprocess.run(
            command, cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT),
                                  "COST_FINALIZATION_LAG_DAYS": "2"},
            capture_output=True, text=True, timeout=300,
        )
    except subprocess.TimeoutExpired:
        return {"outcome": "error", "scenario": scenario, "error": "Child exceeded 300 seconds"}
    if process.returncode:
        return {"outcome": "error", "scenario": scenario, "exitCode": process.returncode,
                "error": process.stderr, "stdout": process.stdout}
    result = json.loads(process.stdout)
    result["childWallSeconds"] = time.perf_counter() - started
    return result


def _p95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def test_isolated_synthetic_plan_api_benchmark():
    if os.getenv("ODCR_PLAN_BENCHMARK") != "1":
        pytest.skip("Set ODCR_PLAN_BENCHMARK=1 for 20 isolated report/API measurements.")
    correctness_only = os.getenv("ODCR_PLAN_BENCHMARK_CORRECTNESS_ONLY") == "1"
    directory = ROOT / ".odcr-plan-benchmark"
    directory.mkdir()
    output = Path(os.getenv("ODCR_PLAN_BENCHMARK_RESULTS", str(RESULTS)))
    output.mkdir(parents=True, exist_ok=True)
    payload = output / "odcr-plan-large-response.json"
    result_path = output / (
        "odcr-plan-backend-correctness.json" if correctness_only else "odcr-plan-backend-measurements.json"
    )
    results = {
        "conditions": {
            "kind": "isolated synthetic backend only; not hosted or end-to-end",
            "command": (
                '$env:ODCR_PLAN_BENCHMARK="1"; '
                + ('$env:ODCR_PLAN_BENCHMARK_CORRECTNESS_ONLY="1"; ' if correctness_only else "")
                + "python -m pytest -q -s tests\\integration\\test_odcr_plan_benchmark.py"
            ),
            "python": sys.version, "platform": platform.platform(), "pyarrow": pa.__version__,
            "cpuCount": os.cpu_count(),
            "percentile": "not applicable: correctness only" if correctness_only else "nearest rank ceil(0.95*n); n=20, rank=19",
            "correctnessOnly": correctness_only,
            "process": "fresh interpreter per sample; no application warmup; OS file cache not flushed",
            "timing": "API call through HttpResponse UTF-8 bytes; includes scope, inventory, history and JSON serialization; excludes child startup and validation",
            "memory": "OS process peak working set sampled after output bytes materialize, before JSON validation; includes imports, distinct state and serialization",
            "isolation": "disk-backed synthetic projection; socket connect prohibited; only external ARG/reference/scope/identity and blob transport replaced",
            "concurrency": "two fresh processes share immutable files; strict exclusive filesystem leases remain available but projection readers do not acquire them; both requests must succeed",
            "transportAccounting": "projection requests include JSON, properties and ranged downloads without reader leases; bytes are JSON+Parquet response bodies. ARG reports mocked logical query calls/body bytes, not Azure pagination. Other external values have no transport.",
            "softReportTargetSeconds": 15, "browserPreparationIncluded": False,
        }, "samples": [], "correctness": [], "concurrent": [],
    }
    try:
        results["fixture"] = _fixture(directory)
        for index in range(0 if correctness_only else 20):
            sample = _child(directory, payload=payload if index == 0 else None)
            results["samples"].append(sample)
            result_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
            print(f"sample {index + 1}/20: {json.dumps(sample)}", flush=True)
        for scenario, restricted in [
            ("complete", True), ("partial", False), ("unmatched", False), ("zero-match", False),
            ("empty", False), ("unavailable", False), ("broken", False),
        ]:
            results["correctness"].append(_child(directory, scenario, restricted=restricted))
        barrier = directory / "concurrent.go"
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(_child, directory, barrier=barrier) for _ in range(2)]
            deadline = time.monotonic() + 30
            while len(list(directory.glob("concurrent.go.*.ready"))) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(list(directory.glob("concurrent.go.*.ready"))) == 2, "Both workers must reach the start barrier"
            barrier.write_text("go")
            results["concurrent"] = [future.result() for future in futures]
        success = [sample for sample in results["samples"] if sample["outcome"] == "success"]
        results["summary"] = {
            "successfulTimingSamples": len(success),
            "failedTimingSamples": len(results["samples"]) - len(success),
            "apiP95Seconds": _p95([sample["apiSeconds"] for sample in success]) if len(success) == 20 else None,
            "peakMiB": max((sample["peakMiB"] for sample in success), default=None),
            "payloadPath": str(payload), "resultPath": str(result_path),
        }
        results["summary"]["backendAloneExceedsSoftReportTarget"] = (
            results["summary"]["apiP95Seconds"] > 15 if len(success) == 20 else None
        )
        result_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(json.dumps(results["summary"]), flush=True)
        assert len(success) == (0 if correctness_only else 20), results
        assert all(result["outcome"] == "success" for result in results["correctness"][:-1])
        assert results["correctness"][-1]["outcome"] == "error"
        assert results["correctness"][-1]["status"] == 502
        assert all(result["status"] == 200 and result["outcome"] == "success"
                   for result in results["concurrent"]), results["concurrent"]
    finally:
        result_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        shutil.rmtree(directory)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--fixture":
            directory = Path(sys.argv[2]).resolve()
            if not directory.is_relative_to(ROOT) or directory == ROOT:
                raise ValueError("Synthetic fixture directory must be a child of the repository.")
            directory.mkdir()
            print(json.dumps({"directory": str(directory), **_fixture(directory)}))
        elif sys.argv[1] == "--child":
            print(json.dumps(_measure(
                Path(sys.argv[2]), sys.argv[3], restricted=sys.argv[4] == "1",
                payload=sys.argv[5] or None, barrier=sys.argv[6] or None,
            )))
        else:
            raise ValueError("Expected --fixture DIRECTORY or --child DIRECTORY SCENARIO RESTRICTED PAYLOAD BARRIER.")
    except Exception:
        traceback.print_exc()
        sys.exit(1)
