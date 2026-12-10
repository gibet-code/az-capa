from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from storage.cost_details_store import PREFIX, CostDetailsStore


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


def test_physical_line_stream_handles_utf8_split_across_network_reads():
    store = CostDetailsStore()
    store._cached_container = MagicMock()
    blob = store._cached_container.get_blob_client.return_value
    raw = b"x" * (1024 * 1024 - 1) + "\u00e9\nnext".encode()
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
    assert max(lengths) <= 1024 * 1024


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
