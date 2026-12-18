"""Opt-in real Blob publication, reuse and reader-safe projection lifecycle."""
from __future__ import annotations

from datetime import date
import os
import uuid

import pytest
from azure.core.credentials import AzureNamedKeyCredential
from azure.storage.blob import BlobServiceClient

from tests.services.test_cost_details_projection import Harness


def test_acquisition_projection_loader_and_reader_safe_flush_on_azurite():
    endpoint = os.getenv("COST_DETAILS_TEST_BLOB_ENDPOINT")
    if not endpoint:
        pytest.skip("Set COST_DETAILS_TEST_BLOB_ENDPOINT to isolated loopback Azurite.")
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("This test accepts only a loopback Azurite endpoint.")
    emulator = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true", api_version="2023-11-03")
    credential = AzureNamedKeyCredential(emulator.credential.account_name, emulator.credential.account_key)
    service = BlobServiceClient(endpoint, credential=credential, api_version="2023-11-03")
    container = service.get_container_client("projection-test-" + uuid.uuid4().hex)
    container.create_container()
    try:
        h = Harness()
        h.container = container
        h.inputs._cached_container = h.store._cached_container = container
        h.acquire()
        h.acquire("two", "second")
        h.build("first")
        assert len(h.read()[1]) == 6
        with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as read:
            h.acquire("one", "replacement")
            result = h.build("replaced")
            assert result["cleanupPending"]
            assert sum(batch.records.num_rows for batch in read.batches()) == 6
        assert h.build("retire")["status"] == "no_work"
        assert len(h.read()[1]) == 6
        with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as read:
            h.builder.flush({"runId": "flush"})
            result = h.builder.step({"runId": "flush"})
            assert result["done"] and result["cleanupPending"]
            assert h.read() == (None, [])
            assert sum(batch.records.num_rows for batch in read.batches()) == 6
        h.builder.flush({"runId": "flush-again"})
        while not h.builder.step({"runId": "flush-again"})["done"]:
            pass
        assert h.inputs.read_current()[0]["snapshots"]
        assert not list(container.list_blobs(name_starts_with="cost-details-projection/runs/first/contributions/"))
        h.build("rebuild")
        assert len(h.read()[1]) == 6
    finally:
        container.delete_container()
