"""Requests shared by the billing reports that Azure prepares, then offers for download.

Every function makes one attempt. Durable owns polling and throttling.
"""
from __future__ import annotations

import http.client
import re
import string
import urllib.error
import urllib.parse
import urllib.request

from ._http import TRANSIENT_STATUS_CODES, retry_after_seconds

ARM = "https://management.azure.com"
TRANSFER_BYTES = 64 * 1024 * 1024
_RATE_LIMIT_HEADERS = (
    "x-ms-ratelimit-microsoft.consumption-retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-clienttype-retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-tenant-retry-after",
)
NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, http.client.IncompleteRead)
# Same wait as a refusal for too many requests, but progress must not blame a limit.
NO_ANSWER = {"status": "throttled", "retryAfter": 30, "noAnswer": True}


def retry_after(headers, fallback: int) -> int:
    """The longest delay Azure asks for, across its standard and rate-limit headers."""
    limits = [retry_after_seconds({"Retry-After": headers.get(name)}, fallback)
              for name in _RATE_LIMIT_HEADERS if headers and headers.get(name)]
    return max([retry_after_seconds(headers, fallback), *limits])


def arm_url(url: str) -> str:
    absolute = urllib.parse.urljoin(ARM, url)
    parsed = urllib.parse.urlsplit(absolute)
    if parsed.scheme != "https" or parsed.netloc != "management.azure.com":
        raise ValueError("Azure returned an unexpected polling origin for a billing report.")
    return absolute


def check_download_url(url: object) -> str:
    if not isinstance(url, str):
        raise ValueError("Azure returned a billing report without a download URL.")
    # urlopen refuses spaces and control characters with an error that contains the signed URL.
    url = urllib.parse.quote(url, safe=string.punctuation)
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https" or parsed.port not in (None, 443)
        or not parsed.hostname or not parsed.hostname.endswith(".blob.core.windows.net")
        or parsed.username or parsed.password or parsed.fragment
    ):
        raise ValueError("Azure returned an unexpected download origin for a billing report.")
    return url


def http_failure(exc: urllib.error.HTTPError, report: str) -> dict:
    if exc.code in TRANSIENT_STATUS_CODES:
        wait = {"status": "throttled", "retryAfter": retry_after(exc.headers, 30)}
        return wait if exc.code == 429 else {**wait, "noAnswer": True}
    # Responses and exception strings can contain signed download URLs.
    return {"status": "error", "error": f"{report} HTTP {exc.code}."}


def _open_range(url: str, start: int, end: int, etag: str | None = None):
    headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
    if etag:
        headers["If-Match"] = etag
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90)


def download_size(url: str, report: str) -> dict:
    """Size of a report whose description doesn't give it."""
    try:
        with _open_range(url, 0, 0) as response:
            match = re.fullmatch(r"bytes 0-0/(\d+)", response.headers.get("Content-Range", ""))
            if response.status != 206 or not match or not response.headers.get("ETag"):
                raise ValueError(f"{report} download does not support byte ranges.")
            return {"status": "ok", "bytes": int(match[1]), "etag": response.headers["ETag"]}
    except urllib.error.HTTPError as exc:
        return http_failure(exc, f"{report} download")
    except NETWORK_ERRORS:
        return dict(NO_ANSWER)


def download_range(url: str, offset: int, total: int, etag: str | None = None) -> dict:
    length = min(TRANSFER_BYTES, total - offset)
    if offset < 0 or length <= 0:
        raise ValueError("Invalid billing report source range.")
    try:
        with _open_range(url, offset, offset + length - 1, etag) as response:
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Compressed billing report downloads cannot be resumed by byte range.")
            if response.status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if not match or tuple(map(int, match.groups())) != (offset, offset + length - 1, total):
                    raise ValueError("The billing report download returned an incorrect byte range.")
            elif response.status != 200 or offset != 0 or total != length:
                raise ValueError("The billing report download does not support the requested byte range.")
            actual_etag = response.headers.get("ETag")
            if not actual_etag or (etag and actual_etag != etag):
                raise ValueError("The billing report download is missing its ETag or changed during transfer.")
            data = response.read(length + 1)
            if len(data) != length:
                raise ValueError("Billing report download byte count mismatch.")
            return {"status": "ok", "data": data, "etag": actual_etag}
    except urllib.error.HTTPError as exc:
        return http_failure(exc, "Billing report download")
    except NETWORK_ERRORS:
        return dict(NO_ANSWER)
