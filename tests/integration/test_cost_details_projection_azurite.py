"""Opt-in real Blob concurrency, retirement grace and disruptive projection flush."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import os
import uuid
from unittest.mock import patch

import pytest
from azure.core.credentials import AzureNamedKeyCredential
from azure.storage.blob import BlobServiceClient

from services.cost_details_projection_loader import CostDetailsProjectionLoader
from storage.cost_details_projection_store import CostDetailsProjectionStore
from tests.services.test_cost_details_projection import Harness


def test_concurrent_projection_readers_retirement_grace_and_disruptive_flush_on_azurite():
    endpoint = os.getenv("COST_DETAILS_TEST_BLOB_ENDPOINT")
    if not endpoint:
        pytest.skip("Set COST_DETAILS_TEST_BLOB_ENDPOINT to isolated loopback Azurite.")
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("This test accepts only a loopback Azurite endpoint.")
    emulator = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true", api_version="2023-11-03")
    credential = AzureNamedKeyCredential(emulator.credential.account_name, emulator.credential.account_key)
    service = BlobServiceClient(endpoint, credential=credential, api_version="2023-11-03")
    independent_service = BlobServiceClient(endpoint, credential=credential, api_version="2023-11-03")
    container = service.get_container_client("projection-test-" + uuid.uuid4().hex)
    container.create_container()
    try:
        h = Harness()
        h.container = container
        h.inputs._cached_container = h.store._cached_container = container
        independent_store = CostDetailsProjectionStore()
        independent_store._cached_container = independent_service.get_container_client(container.container_name)
        independent_loader = CostDetailsProjectionLoader(independent_store)
        h.acquire()
        h.acquire("two", "second")
        h.build("first")
        assert len(h.read()[1]) == 6
        retired_at = datetime.now(timezone.utc)
        with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as first, \
                independent_loader.open(date(2026, 11, 1), date(2026, 11, 30)) as second:
            h.acquire("one", "replacement")
            with patch("services.cost_details_projection.datetime", wraps=datetime) as clock:
                clock.now.return_value = retired_at
                assert h.build("replaced")["cleanupPending"]
                clock.now.return_value = retired_at + timedelta(hours=24, microseconds=-1)
                assert h.build("before-grace")["cleanupPending"]
                assert first.metadata.generation == second.metadata.generation == "first"
                assert sum(batch.records.num_rows for batch in first.batches()) == 6
                assert sum(batch.records.num_rows for batch in second.batches()) == 6
                assert h.read()[0].generation == "replaced"
                clock.now.return_value = retired_at + timedelta(hours=24)
                assert not h.build("at-grace")["cleanupPending"]
            with pytest.raises(ValueError, match="page is missing"):
                list(first.batches())
        with h.loader.open(date(2026, 11, 1), date(2026, 11, 30)) as first, \
                independent_loader.open(date(2026, 11, 1), date(2026, 11, 30)) as second:
            h.builder.flush({"runId": "flush"})
            assert h.read() == (None, [])
            while not h.builder.step({"runId": "flush"})["done"]:
                pass
            for read in (first, second):
                with pytest.raises(ValueError, match="page is missing"):
                    list(read.batches())
        assert h.store.read_current()[0]["retired"] == []
        assert h.inputs.read_current()[0]["snapshots"]
        assert not list(container.list_blobs(name_starts_with="cost-details-projection/runs/first/contributions/"))
        h.build("rebuild")
        assert len(h.read()[1]) == 6
    finally:
        container.delete_container()
        independent_service.close()
        service.close()
        emulator.close()
