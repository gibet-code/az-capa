from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError

from storage.cost_details_store import CURRENT, PREFIX, CostDetailsStore


def test_raw_blocks_commit_only_at_end_and_are_retryable():
    store = CostDetailsStore()
    container = MagicMock()
    store._cached_container = container
    blob = container.get_blob_client.return_value
    blob.get_blob_properties.return_value.size = 9
    store.stage_range("raw", 0, b"abcd", 9, 4)
    assert not blob.commit_block_list.called
    store.stage_range("raw", 4, b"efgh", 9, 4)
    store.stage_range("raw", 8, b"i", 9, 4)
    store.stage_range("raw", 8, b"i", 9, 4)
    expected = [base64.b64encode(f"{offset:020d}".encode()).decode() for offset in (0, 4, 8)]
    assert blob.commit_block_list.call_args.args[0] == expected
    assert blob.stage_block.call_args.args[0] == expected[-1]
    blob.get_blob_properties.return_value.size = 8
    with pytest.raises(ValueError, match="size"):
        store.stage_range("raw", 8, b"i", 9, 4)


@pytest.mark.parametrize("read_mib", [1, 2, 4])
def test_physical_line_stream_handles_utf8_split_across_network_reads(monkeypatch, read_mib):
    read_bytes = read_mib * 1024 * 1024
    monkeypatch.setattr("storage.cost_details_store.READ_BYTES", read_bytes)
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    blob = store._cached_container.get_blob_client.return_value
    raw = b"x" * (read_bytes - 1) + "\u00e9\nnext".encode()
    lengths = []

    def download(*, offset, length, max_concurrency):
        lengths.append(length)
        result = MagicMock()
        result.readall.return_value = raw[offset:offset + length]
        return result

    blob.download_blob.side_effect = download
    lines = list(store.physical_lines("raw", 0, len(raw)))
    assert lines[0][1].decode().endswith("\u00e9\n")
    assert lines[-1] == (len(raw), b"next")
    assert lengths == [read_bytes, len(raw) - read_bytes]


def test_cleanup_is_bounded_and_never_touches_other_namespaces():
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    store._cached_container.list_blobs.return_value = (
        SimpleNamespace(name=f"{PREFIX}runs/job/{index}") for index in range(1000)
    )
    assert store.delete_step(PREFIX) == {"deleted": 100, "done": False}
    assert len(store._cached_container.delete_blobs.call_args.args) == 100
    with pytest.raises(ValueError, match="namespace"):
        store.delete_step("other-data/")


@pytest.mark.parametrize("flush,source_id,expected_sources", [
    (False, None, {"one", "two"}),
    (True, None, {"one", "two", "recent"}),
    (True, "one", {"one"}),
])
def test_staging_cleanup_includes_uncommitted_uploads_and_preserves_protected_generations(
    flush, source_id, expected_sources,
):
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    now = datetime.now(timezone.utc)
    names = {source: f"{PREFIX}runs/abandoned/{source}/2026-11/raw/0.csv"
             for source in ("one", "two", "recent")}
    active = f"{PREFIX}runs/active/one/2026-11/raw/0.csv"
    published = f"{PREFIX}runs/published/one/2026-11/"
    retired = f"{PREFIX}runs/retired/one/2026-11/"
    store.get_json = MagicMock(return_value={
        "snapshots": {"one/2026-11": {"prefix": published}},
        "retired": [{"prefix": retired}],
    })
    blobs = [
        SimpleNamespace(name=name, last_modified=now - timedelta(hours=1 if source == "recent" else 49))
        for source, name in names.items()
    ] + [
        SimpleNamespace(name=name, last_modified=now - timedelta(hours=49))
        for name in (active, published + "parquet/part.parquet", retired + "raw/0.csv")
    ]
    pages = MagicMock()
    pages.__next__.return_value = blobs
    pages.continuation_token = "next-page"
    store._cached_container.list_blobs.return_value.by_page.return_value = pages
    result = store.expire_staging_step("active", {"phase": "runs", "token": "previous-page"},
                                      flush=flush, source_id=source_id)
    assert result == {"deleted": len(expected_sources), "cursor": {"phase": "runs", "token": "next-page"}}
    store._cached_container.list_blobs.assert_called_once_with(
        name_starts_with=PREFIX + "runs/", results_per_page=100, include=["uncommittedblobs"],
    )
    store._cached_container.list_blobs.return_value.by_page.assert_called_once_with(
        continuation_token="previous-page",
    )
    assert set(store._cached_container.delete_blobs.call_args.args) == {
        names[source] for source in expected_sources
    }


def test_pointer_commit_requires_matching_etag_and_initial_create_cannot_overwrite():
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    blob = store._cached_container.get_blob_client.return_value
    store.commit_current({"snapshots": {}}, "etag")
    assert blob.upload_blob.call_args.kwargs["etag"] == "etag"
    assert blob.upload_blob.call_args.kwargs["match_condition"] == MatchConditions.IfNotModified
    store.commit_current({"snapshots": {}}, None)
    assert blob.upload_blob.call_args.kwargs["overwrite"] is False


def test_active_reader_defers_retirement_and_published_generations_cannot_be_deleted():
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    prefix = PREFIX + "runs/old/source/2026-11/"
    store.get_json = MagicMock(return_value={"snapshots": {"key": {"prefix": prefix}}})
    with pytest.raises(ValueError, match="published"):
        store.retire_step(prefix)
    store.get_json.return_value = {"snapshots": {}}
    error = HttpResponseError(message="Reader active")
    error.error_code = "LeaseAlreadyPresent"
    store._cached_container.get_blob_client.return_value.acquire_lease.side_effect = error
    assert store.retire_step(prefix) == {"deleted": 0, "done": False, "readerPending": True}
    assert not store._cached_container.delete_blobs.called


def test_reader_pin_releases_on_exception():
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    lease = store._cached_container.get_blob_client.return_value.acquire_lease.return_value
    with pytest.raises(RuntimeError):
        with store.pin_snapshot(PREFIX + "runs/job/source/2026-11/manifest.json") as pin:
            assert pin is lease
            raise RuntimeError("reader failed")
    lease.release.assert_called_once()
