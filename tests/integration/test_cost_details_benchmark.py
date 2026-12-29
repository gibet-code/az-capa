"""Opt-in synthetic loopback/file benchmark; never contacts Azure."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def _peak_mib():
    if sys.platform == "win32":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage",
                )
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        get_memory = ctypes.windll.psapi.GetProcessMemoryInfo
        get_memory.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        get_memory.restype = wintypes.BOOL
        if not get_memory(
            kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb,
        ):
            raise ctypes.WinError()
        return counters.PeakWorkingSetSize / 1024**2
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)


def _transfer(mib, concurrency=None, total_mib=96):
    from clients import cost_details

    cost_details.TRANSFER_BYTES = mib * 1024**2
    total = total_mib * 1024**2
    ranges = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            start, end = map(int, self.headers["Range"][6:].split("-"))
            ranges.append((start, end))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("ETag", '"synthetic"')
            self.end_headers()
            remaining = end - start + 1
            block = b"x" * 65536
            while remaining:
                count = min(remaining, len(block))
                self.wfile.write(block[:count])
                remaining -= count

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/synthetic"
    if concurrency is not None:
        from services import cost_details as service
        from storage.cost_details_store import CostDetailsStore

        service._DOWNLOAD_CONCURRENCY = concurrency

        class Store(CostDetailsStore):
            def get_json(self, name):
                return {"parts": [{"url": url, "bytes": total}]}

            def stage_range(self, name, offset, data, total, block_bytes):
                pass

        pipeline = service.CostDetailsPipeline(Store(), check_owner=lambda run_id: None)
    offset = 0
    etag = None
    started = time.perf_counter()
    try:
        while offset < total:
            if concurrency is None:
                result = cost_details.download_range(url, offset, total)
                offset += len(result["data"])
            else:
                result = pipeline.transfer({"unit": {"prefix": "synthetic/"}, "part": 0,
                                            "offset": offset, "etag": etag})
                assert result["status"] == "ok"
                offset, etag = result["offset"], result["etag"]
            del result
        elapsed = time.perf_counter() - started
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    return {"mode": "transfer", "rangeMiB": mib, "sourceMiB": total_mib, "concurrency": concurrency or 1,
            "productionTransfer": concurrency is not None, "includesBlobStaging": False,
            "seconds": round(elapsed, 3), "requests": len(ranges),
            "MiBPerSecond": round(total_mib / elapsed, 1), "peakMiB": round(_peak_mib(), 1)}


def _conversion(mib, row_group, read_mib=1):
    from services import cost_details
    from storage import cost_details_store
    import pyarrow.parquet as pq

    cost_details._FILE_INPUT_BYTES = mib * 1024**2
    cost_details._BATCH_ROWS = row_group
    cost_details_store.READ_BYTES = read_mib * 1024**2
    with tempfile.TemporaryDirectory(prefix="cost-details-benchmark-") as directory:
        source = Path(directory) / "source.csv"
        with source.open("wb") as stream:
            stream.write(b"Date,SubscriptionId,Quantity,CostInBillingCurrency,Tags,FutureColumn\n")
            for index in range(160_000):
                stream.write(f"2026-11-{1 + index % 30:02d},sub-{index % 500},1,-0.0000001,".encode()
                             + b"x" * 256 + b",preserved\n")
        total = source.stat().st_size

        class Store(cost_details_store.CostDetailsStore):
            files = 0
            output_bytes = 0
            rows = 0
            temp_bytes = 0

            reads = 0

            def container(self):
                return self

            def get_blob_client(self, name):
                return self

            def download_blob(self, *, offset, length, max_concurrency):
                self.reads += 1
                with source.open("rb") as stream:
                    stream.seek(offset)
                    data = stream.read(length)
                return SimpleNamespace(readall=lambda: data)

            def put_parquet_file(self, name, stream, *, renew=None):
                size = stream.seek(0, 2)
                self.temp_bytes = max(self.temp_bytes, size)
                stream.seek(0)
                target = Path(directory) / "output.parquet"
                with target.open("wb") as output:
                    shutil.copyfileobj(stream, output, length=cost_details_store.READ_BYTES)
                self.files += 1
                self.output_bytes += size
                with pq.ParquetFile(target) as file:
                    self.rows += file.metadata.num_rows
                return size

        store = Store()
        position = {"offset": 0, "columns": None}
        started = time.perf_counter()
        while not position.get("done"):
            position = cost_details.convert_batch(store, "source", total, position["offset"], position["columns"], "out")
        elapsed = time.perf_counter() - started
        assert store.rows == 160_000
        return {"mode": "conversion", "inputCapMiB": mib, "targetMiB": cost_details._FILE_BYTES / 1024**2,
                "rowGroup": row_group, "readMiB": read_mib,
                "readRequests": store.reads, "rows": store.rows,
                "seconds": round(elapsed, 3), "files": store.files, "outputBytes": store.output_bytes,
                "MiBPerSecond": round(total / 1024**2 / elapsed, 1), "peakMiB": round(_peak_mib(), 1),
                "peakOutputTempBytes": store.temp_bytes}


def test_synthetic_transfer_and_file_choices():
    if os.getenv("COST_DETAILS_BENCHMARK") != "1":
        pytest.skip("Set COST_DETAILS_BENCHMARK=1 for the isolated synthetic benchmark.")
    root = Path(__file__).resolve().parents[2]
    choices = [("transfer", "8"), ("transfer", "32"), ("transfer", "64"), ("transfer", "80"),
               ("transfer", "64", "1"), ("transfer", "64", "2"),
               ("transfer", "64", "2", "384"), ("transfer", "64", "4", "384"),
               ("transfer", "64", "4", "640"), ("transfer", "64", "8", "640"),
               ("conversion", "32", "8192", "2"), ("conversion", "512", "8192", "2")]
    for choice in choices:
        result = subprocess.run(
            [sys.executable, "-m", "tests.integration.test_cost_details_benchmark", *choice],
            cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, result.stderr
        print(result.stdout.strip())


def test_streaming_conversion_file_and_memory_budget():
    if os.getenv("COST_DETAILS_BENCHMARK") != "1":
        pytest.skip("Set COST_DETAILS_BENCHMARK=1 for the isolated synthetic benchmark.")
    result = subprocess.run(
        [sys.executable, "-m", "tests.integration.test_cost_details_benchmark", "conversion", "512", "8192", "2"],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    measured = json.loads(result.stdout)
    print(result.stdout.strip())
    assert measured["rows"] == 160_000
    assert measured["files"] == 1
    assert measured["seconds"] <= 30
    assert measured["peakMiB"] <= 256
    assert measured["peakOutputTempBytes"] <= 96 * 1024**2


if __name__ == "__main__":
    print(json.dumps(_transfer(int(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else None,
                              int(sys.argv[4]) if len(sys.argv) > 4 else 96) if sys.argv[1] == "transfer"
                     else _conversion(int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]) if len(sys.argv) > 4 else 1)))
