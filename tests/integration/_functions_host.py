"""An isolated local Functions host on Azurite, for opt-in end-to-end tests."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

import pytest


def required_endpoint() -> str:
    endpoint = os.getenv("COST_DETAILS_TEST_BLOB_ENDPOINT")
    if os.getenv("COST_DETAILS_DURABLE_TEST") != "1" or not endpoint:
        pytest.skip("Set COST_DETAILS_DURABLE_TEST=1 and COST_DETAILS_TEST_BLOB_ENDPOINT for local Durable validation.")
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("Durable validation accepts only loopback Azurite.")
    return endpoint


def http_json(url, data=None):
    request = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


@contextmanager
def functions_host(tmp_path: Path, app_source: str):
    """Start the app, then yield its base URL and ``run(route, body)``, which waits for a run to finish."""
    endpoint = required_endpoint()
    from azure.storage.blob import BlobLeaseClient, BlobServiceClient
    from azure.data.tables import TableServiceClient
    from azure.storage.queue import QueueServiceClient

    root = Path(__file__).resolve().parents[2]
    unique = "cdtest" + uuid.uuid4().hex[:12]
    emulator = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true", api_version="2023-11-03")
    port = int(endpoint.split(":")[2].split("/")[0])
    connection = (f"DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey={emulator.credential.account_key};"
                  f"BlobEndpoint={endpoint};QueueEndpoint=http://127.0.0.1:{port+1}/devstoreaccount1;"
                  f"TableEndpoint=http://127.0.0.1:{port+2}/devstoreaccount1;")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        http_port = listener.getsockname()[1]
    (tmp_path / "function_app.py").write_text(f"import sys\nsys.path.insert(0, {str(root)!r})\n" + app_source)
    (tmp_path / "host.json").write_text(json.dumps({
        "version": "2.0", "extensionBundle": {"id": "Microsoft.Azure.Functions.ExtensionBundle", "version": "[4.*, 5.0.0)"},
        "extensions": {"http": {"routePrefix": ""}, "durableTask": {
            "hubName": unique, "storageProvider": {
                "maxQueuePollingInterval": "00:00:01", "useTablePartitionManagement": False,
            },
        }},
    }))
    table_names = {key: unique + suffix for key, suffix in (
        ("SCHEDULER_RUN_STATE_TABLE_NAME", "RunState"), ("SCHEDULER_RUN_HISTORY_TABLE_NAME", "RunHistory"),
        ("SCHEDULER_CONFIG_TABLE_NAME", "Config"), ("FEATURE_ACTIVATION_TABLE_NAME", "Features"),
    )}
    environment = {
        **os.environ, **table_names, "AzureWebJobsStorage": connection, "FUNCTIONS_WORKER_RUNTIME": "python",
        "AZ_CAPACITY_LOCAL_DEVELOPMENT": "true", "COST_DETAILS_BLOB_CONTAINER": unique, "AZURE_REFERENCE_DATA_BLOB_CONTAINER": unique + "-reference",
        "PYTHONPATH": str(tmp_path) + os.pathsep + str(root),
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "VIRTUAL_ENV": sys.prefix,
        "AzureWebJobsScriptRoot": str(tmp_path),
        "AzureWebJobs.data_collection_dispatch.Disabled": "true",
        "DATA_COLLECTION_DISPATCH_SCHEDULE": "0 0 0 1 1 *",
        "COST_DETAILS_RETENTION_MONTHS": "2", "COST_DETAILS_FINALIZATION_DAY": "5",
        "AzureWebJobsSecretStorageType": "files",
        "languageWorkers__python__defaultExecutablePath": sys.executable,
        "FUNCTIONS_WORKER_RUNTIME_VERSION": f"{sys.version_info.major}.{sys.version_info.minor}",
    }
    log_path = tmp_path / "host.log"
    process = None
    try:
        with log_path.open("w") as log:
            process = subprocess.Popen([shutil.which("func"), "start", "--python", "--verbose", "--port", str(http_port)],
                                       cwd=tmp_path, env=environment, stdout=log, stderr=subprocess.STDOUT)
        base = f"http://127.0.0.1:{http_port}"
        deadline = time.monotonic() + 120
        while True:
            try:
                http_json(base + "/test/data")
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("Isolated Functions host did not become ready:\n" + log_path.read_text()[-8000:])
                time.sleep(1)

        def run(route, operation):
            started = http_json(base + route, operation)
            assert started["status"] == "started", started
            deadline = time.monotonic() + 180
            progress = []
            while time.monotonic() < deadline:
                status = http_json(base + "/test/status/" + started["instanceId"])
                progress.append(status.get("customStatus"))
                if status["runtimeStatus"] in {"Completed", "Failed", "Terminated"}:
                    assert status["runtimeStatus"] == "Completed", status
                    return status, progress
                time.sleep(.5)
            pytest.fail("Synthetic Durable operation timed out:\n" + log_path.read_text()[-8000:])

        yield base, run
    finally:
        if process is not None and process.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["powershell", "-NoProfile", "-Command",
                                "function StopTree([int]$processId) { "
                                "Get-CimInstance Win32_Process | Where-Object ParentProcessId -eq $processId | "
                                "ForEach-Object { StopTree $_.ProcessId }; "
                                "Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue }; "
                                f"StopTree {process.pid}"],
                               capture_output=True, timeout=30)
            else:
                process.terminate()
            process.wait(timeout=30)
        blob_service = BlobServiceClient.from_connection_string(connection, api_version="2023-11-03")
        for container in blob_service.list_containers(name_starts_with=unique):
            client = blob_service.get_container_client(container["name"])
            if client.get_container_properties().lease.status == "locked":
                BlobLeaseClient(client).break_lease(lease_break_period=0)
            client.delete_container()
        table_service = TableServiceClient.from_connection_string(connection)
        for table in table_service.list_tables():
            if table.name.lower().startswith(unique):
                table_service.delete_table(table.name)
        queue_service = QueueServiceClient.from_connection_string(connection, api_version="2023-11-03")
        for queue in queue_service.list_queues(name_starts_with=unique):
            queue_service.delete_queue(queue["name"])
