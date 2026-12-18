from __future__ import annotations

import base64
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import pyarrow as pa
import pyarrow.parquet as pq
from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError

from storage.cost_details_store import CURRENT, PREFIX, CostDetailsSnapshotRead, CostDetailsStore
from tests.storage._fake_blob import FakeContainer


def test_disk_backed_parquet_upload_uses_bounded_blocks_and_only_commits_complete_files(monkeypatch):
    monkeypatch.setattr("storage.cost_details_store.READ_BYTES", 4)
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    blob = store._cached_container.get_blob_client.return_value
    renew = MagicMock()
    stream = io.BytesIO(b"complete-parquet")
    stream.seek(5)
    assert store.put_parquet_file("out", stream, renew=renew) == 16
    assert [call.args[1] for call in blob.stage_block.call_args_list] == [b"comp", b"lete", b"-par", b"quet"]
    assert renew.call_count == 5
    assert blob.commit_block_list.call_args.args[0] == [
        base64.b64encode(f"{offset:020d}".encode()).decode() for offset in range(0, 16, 4)
    ]
    blob.reset_mock()
    blob.stage_block.side_effect = RuntimeError("Synthetic transfer failure")
    with pytest.raises(RuntimeError, match="transfer failure"):
        store.put_parquet_file("out", stream)
    blob.commit_block_list.assert_not_called()


def test_conversion_checkpoint_is_first_writer_wins_and_returns_committed_endpoint():
    store = CostDetailsStore()
    store._cached_container = FakeContainer()
    winner = {"offset": 123, "sourceRows": 10, "shards": [{"blob": "first"}]}
    loser = {"offset": 456, "sourceRows": 30, "shards": [{"blob": "second"}]}
    assert store.commit_conversion("checkpoint", winner) == winner
    assert store.commit_conversion("checkpoint", loser) == winner
    assert store.get_json("checkpoint") == winner


def test_lost_reader_protection_during_file_upload_does_not_replace_committed_blob(monkeypatch):
    monkeypatch.setattr("storage.cost_details_store.READ_BYTES", 4)
    store = CostDetailsStore()
    store._cached_container = FakeContainer()
    store.put_parquet("out", b"previous")
    renew = MagicMock(side_effect=[None, RuntimeError("Reader lease lost")])
    with pytest.raises(RuntimeError, match="lease lost"):
        store.put_parquet_file("out", io.BytesIO(b"complete-parquet"), renew=renew)
    assert store._cached_container.data["out"] == b"previous"


@pytest.mark.parametrize("failure", [None, "truncated", "etag", "lease"])
def test_parquet_spooling_uses_bounded_conditioned_ranges_and_preserves_reader_failures(monkeypatch, failure):
    monkeypatch.setattr("storage.cost_details_store.PARQUET_READ_BYTES", 128)
    buffer = io.BytesIO()
    expected = pa.table({"Evidence": range(1000)})
    pq.write_table(expected, buffer)
    raw = buffer.getvalue()
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    blob = store._cached_container.get_blob_client.return_value
    blob.get_blob_properties.return_value = SimpleNamespace(size=len(raw), etag='"immutable"')
    renew = MagicMock()
    downloaded = []

    def download(*, offset, length, max_concurrency, etag, match_condition):
        assert length <= 128 and max_concurrency == 1
        assert etag == '"immutable"' and match_condition == MatchConditions.IfNotModified
        downloaded.append((offset, length))
        if failure == "etag" and offset:
            raise HttpResponseError("ETag changed.")
        data = raw[offset:offset + length]
        if failure == "truncated" and offset:
            data = data[:-1]
        return SimpleNamespace(readall=lambda: data)

    blob.download_blob.side_effect = download
    if failure == "lease":
        renew.side_effect = [None, None, RuntimeError("Reader lease lost.")]
    if failure is None:
        with store.open_parquet("input", renew) as file:
            assert file.read().equals(expected)
        assert downloaded == [(offset, min(128, len(raw) - offset)) for offset in range(0, len(raw), 128)]
        assert renew.call_count == 2 * len(downloaded)
    else:
        with pytest.raises((ValueError, HttpResponseError, RuntimeError)):
            with store.open_parquet("input", renew):
                pytest.fail("A failed read must not expose a partial Parquet file.")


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


@pytest.fixture
def snapshot_input():
    store = CostDetailsStore()
    store._cached_container = FakeContainer()
    snapshot = {
        "key": "source/month", "generation": "one", "metric": "AmortizedCost",
        "manifest": "different-layout/input.json", "rows": 18_000, "shardCount": 2,
    }
    buffer = io.BytesIO()
    pq.write_table(pa.table({"Evidence": range(9000), "Other": ["intact"] * 9000}), buffer)
    for index in range(2):
        blob = f"different-layout/volume-{index}"
        store.put_parquet(blob, buffer.getvalue())
        store.put_json(f"different-layout/page-{index:08d}.json", {"shards": [{"blob": blob, "rows": 9000}]})
    store.put_json(snapshot["manifest"], {
        "schemaVersion": 2, "metric": "AmortizedCost", "summary": snapshot,
        "pagePrefix": "different-layout/page-", "pageCount": 2,
    })
    return store, snapshot


def test_snapshot_reader_resumes_opaque_cursor_with_bounded_selected_record_batches(snapshot_input):
    store, snapshot = snapshot_input
    with store.open_reader() as first:
        with first.step(snapshot) as chunk:
            assert chunk.schema.names == ["Evidence", "Other"]
            batches = list(chunk.batches(["Evidence"]))
            assert [batch.num_rows for batch in batches] == [8192, 808]
            cursor = chunk.cursor
            assert chunk.progress == .5
    assert not store._cached_container.leases
    with pytest.raises(RuntimeError, match="closed"):
        with first.step(snapshot, cursor):
            pass
    with pytest.raises(RuntimeError, match="closed"):
        list(chunk.batches())
    with store.open_reader() as resumed:
        values = []
        while True:
            with resumed.step(snapshot, cursor) as chunk:
                if chunk.complete:
                    break
                if chunk.schema is not None:
                    values.extend(value for batch in chunk.batches(["Evidence"])
                                  for value in batch.column("Evidence").to_pylist())
                cursor = chunk.cursor
        assert values == list(range(9000))
    assert not store._cached_container.leases


def test_snapshot_reader_rejects_partial_consumption_and_releases_pin(snapshot_input):
    store, snapshot = snapshot_input
    with pytest.raises(RuntimeError, match="Fully consume"):
        with store.open_reader() as read:
            with read.step(snapshot) as chunk:
                assert next(chunk.batches()).num_rows == 8192
    assert not store._cached_container.leases


@pytest.mark.parametrize("columns", [[], ["Evidence", "Evidence"], ["Missing"]])
def test_snapshot_reader_rejects_invalid_column_selection(snapshot_input, columns):
    store, snapshot = snapshot_input
    with pytest.raises(ValueError, match="columns"):
        with store.open_reader() as read:
            with read.step(snapshot) as chunk:
                list(chunk.batches(columns))
    assert not store._cached_container.leases


@pytest.mark.parametrize("damage", ["invalid-cursor", "different-snapshot", "decoded-rows", "final-accounting"])
def test_snapshot_reader_fails_invalid_cursor_or_accounting_instead_of_skipping(snapshot_input, damage):
    store, snapshot = snapshot_input
    if damage == "invalid-cursor":
        cursor = "not-a-cursor"
        message = "cursor"
    elif damage == "different-snapshot":
        cursor = CostDetailsSnapshotRead.legacy_cursor(
            {**snapshot, "generation": "other"}, page=0, shard=0, rows=0, shards=0,
        )
        message = "different snapshot"
    elif damage == "decoded-rows":
        cursor = None
        store.put_json("different-layout/page-00000000.json", {
            "shards": [{"blob": "different-layout/volume-0", "rows": 9001}],
        })
        message = "row count"
    else:
        cursor = CostDetailsSnapshotRead.legacy_cursor(snapshot, page=2, shard=0, rows=0, shards=0)
        message = "accounting"
    with pytest.raises(ValueError, match=message):
        with store.open_reader() as read:
            with read.step(snapshot, cursor) as chunk:
                list(chunk.batches())
    assert not store._cached_container.leases
