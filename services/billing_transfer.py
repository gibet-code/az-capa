"""Copy a signed billing report to private storage, by ranges that can be resumed."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from clients import billing_reports as client

DOWNLOAD_CONCURRENCY = 8


def copy_ranges(store, url: str, target: str, *, total: int, offset: int, etag: str | None,
                check_owner: Callable[[], None]) -> dict:
    """Copy the next ranges and return the new position. Nothing is stored unless all succeed."""
    if offset < 0 or offset >= total:
        raise ValueError("Invalid billing report source range.")
    offsets = range(offset, min(total, offset + DOWNLOAD_CONCURRENCY * client.TRANSFER_BYTES), client.TRANSFER_BYTES)
    with ThreadPoolExecutor(max_workers=DOWNLOAD_CONCURRENCY) as executor:
        futures = [executor.submit(client.download_range, url, start, total, etag) for start in offsets]
        results = [future.result() for future in futures]
    failures = [result for result in results if result["status"] != "ok"]
    if failures:
        errors = [result for result in failures if result["status"] == "error"]
        return errors[0] if errors else max(failures, key=lambda result: result["retryAfter"])
    etag = results[0]["etag"]
    if any(result["etag"] != etag for result in results):
        raise ValueError("The billing report changed between parallel ranges.")
    # Stage in byte order so the final range cannot commit before its peers.
    for start, result in zip(offsets, results):
        check_owner()
        store.stage_range(target, start, result["data"], total, client.TRANSFER_BYTES)
    end = offsets[-1] + len(results[-1]["data"])
    return {"status": "ok", "offset": end, "total": total, "etag": etag, "done": end == total}
