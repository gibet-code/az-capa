"""Single-attempt Cost Details requests; Durable owns polling and throttling."""
from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from ._http import TRANSIENT_STATUS_CODES, retry_after_seconds

_ARM = "https://management.azure.com"
_API_VERSION = "2026-08-01"
TRANSFER_BYTES = 64 * 1024 * 1024
MAX_HISTORY_MONTHS = 13


def _arm_url(url: str) -> str:
    absolute = urllib.parse.urljoin(_ARM, url)
    parsed = urllib.parse.urlsplit(absolute)
    if parsed.scheme != "https" or parsed.netloc != "management.azure.com":
        raise ValueError("Cost Details returned an unexpected polling origin.")
    return absolute


def _parts(payload: dict) -> list[dict]:
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        raise ValueError("Cost Details completed without a manifest.")
    if str(manifest.get("dataFormat", "")).lower() != "csv" or manifest.get("compressData") is not False:
        raise ValueError("Cost Details must return uncompressed CSV.")
    blobs = manifest.get("blobs")
    if not isinstance(blobs, list) or type(manifest.get("blobCount")) is not int or manifest["blobCount"] != len(blobs):
        raise ValueError("Invalid Cost Details blob count.")
    parts = []
    empty_report = str(payload.get("status", "")).lower() == "nodatafound"
    for blob in blobs:
        if not isinstance(blob, dict):
            raise ValueError("Invalid Cost Details blob.")
        url, size = blob.get("blobLink"), blob.get("byteCount")
        if not isinstance(url, str):
            raise ValueError("Missing Cost Details download URL.")
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme != "https" or parsed.port not in (None, 443)
            or not parsed.hostname or not parsed.hostname.endswith(".blob.core.windows.net")
            or parsed.username or parsed.password or parsed.fragment
        ):
            raise ValueError("Unexpected Cost Details download origin.")
        if type(size) is not int or size < 0 or (size == 0 and not empty_report) or size > TRANSFER_BYTES * 50_000:
            raise ValueError("Cost Details part exceeds supported block count or has an invalid size.")
        if empty_report and size:
            raise ValueError("Cost Details NoDataFound report contains nonempty data.")
        if size:
            parts.append({"url": url, "bytes": size})
    if type(manifest.get("byteCount")) is not int or sum(part["bytes"] for part in parts) != manifest["byteCount"]:
        raise ValueError("Cost Details manifest byte count does not match its parts.")
    return parts


def _coverage_boundary(value: str) -> datetime:
    try:
        boundary = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Cost Details returned an invalid coverage boundary.") from exc
    return boundary.replace(tzinfo=timezone.utc) if boundary.tzinfo is None else boundary.astimezone(timezone.utc)


def _http_failure(exc: urllib.error.HTTPError) -> dict:
    if exc.code in TRANSIENT_STATUS_CODES:
        return {"status": "throttled", "retryAfter": retry_after_seconds(exc.headers, 30)}
    # Responses and exception strings can contain signed download URLs.
    return {"status": "error", "error": f"Cost Details HTTP {exc.code}."}


def request_report(scope: str, token: str, start: str, end: str, metric: str, poll_url: str | None = None) -> dict:
    if metric != "AmortizedCost":
        raise ValueError("Cost Details acquisition requires AmortizedCost.")
    encoded_scope = urllib.parse.quote(scope, safe="/")
    url = _arm_url(poll_url) if poll_url else (
        f"{_ARM}{encoded_scope}/providers/Microsoft.CostManagement/generateCostDetailsReport?api-version={_API_VERSION}"
    )
    body = None if poll_url else json.dumps({
        "metric": metric, "timePeriod": {"start": start, "end": end},
    }).encode()
    request = urllib.request.Request(url, data=body, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
    }, method="GET" if poll_url else "POST")
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            if response.status == 204:
                raise ValueError("Cost Details HTTP 204 has no verifiable report manifest.")
            body = response.read(8 * 1024 * 1024 + 1)
            if len(body) > 8 * 1024 * 1024:
                raise ValueError("Cost Details response exceeds the 8 MiB manifest limit.")
            payload = {} if response.status == 202 and not body.strip() else json.loads(body)
            status = str(payload.get("status", "")).lower()
            if status in {"failed", "canceled", "cancelled"} or payload.get("error"):
                return {"status": "error", "error": "Cost Details report generation failed."}
            if status in {"completed", "succeeded", "nodatafound"}:
                context = payload.get("manifest", {}).get("requestContext", {})
                requested = context.get("requestBody", {})
                period = requested.get("timePeriod")
                if (
                    urllib.parse.unquote(context.get("requestScope", "")).strip("/").lower()
                    != scope.strip("/").lower()
                    or requested.get("metric") != "AmortizedCost"
                    or not isinstance(period, dict)
                    or _coverage_boundary(period.get("start")) != _coverage_boundary(start)
                    or _coverage_boundary(period.get("end")) != _coverage_boundary(end)
                ):
                    raise ValueError("Cost Details report scope, metric or coverage does not match the request.")
                return {"status": "ok", "parts": _parts(payload)}
            if status not in {"", "running", "inprogress", "notstarted", "accepted"}:
                raise ValueError("Unexpected Cost Details generation status.")
            location = response.headers.get("Location") or response.headers.get("Azure-AsyncOperation") or poll_url
            if not location or (response.status == 200 and not status):
                raise ValueError("Cost Details did not supply a valid polling response.")
            return {"status": "pending", "pollUrl": _arm_url(location),
                    "retryAfter": max(10, retry_after_seconds(response.headers, 10))}
    except urllib.error.HTTPError as exc:
        return _http_failure(exc)
    except (urllib.error.URLError, TimeoutError, http.client.IncompleteRead):
        return {"status": "throttled", "retryAfter": 30}


def download_range(url: str, offset: int, total: int, etag: str | None = None) -> dict:
    length = min(TRANSFER_BYTES, total - offset)
    if offset < 0 or length <= 0:
        raise ValueError("Invalid Cost Details source range.")
    headers = {"Range": f"bytes={offset}-{offset + length - 1}", "Accept-Encoding": "identity"}
    if etag:
        headers["If-Match"] = etag
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Compressed Cost Details downloads cannot be resumed by byte range.")
            if response.status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if not match or tuple(map(int, match.groups())) != (offset, offset + length - 1, total):
                    raise ValueError("Cost Details returned an incorrect byte range.")
            elif response.status != 200 or offset != 0 or total != length:
                raise ValueError("Cost Details download does not support the requested byte range.")
            actual_etag = response.headers.get("ETag")
            if not actual_etag or (etag and actual_etag != etag):
                raise ValueError("Cost Details download is missing its ETag or changed during transfer.")
            data = response.read(length + 1)
            if len(data) != length:
                raise ValueError("Cost Details download byte count mismatch.")
            return {"status": "ok", "data": data, "etag": actual_etag}
    except urllib.error.HTTPError as exc:
        return _http_failure(exc)
    except (urllib.error.URLError, TimeoutError, http.client.IncompleteRead):
        return {"status": "throttled", "retryAfter": 30}
