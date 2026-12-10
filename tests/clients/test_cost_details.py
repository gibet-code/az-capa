from __future__ import annotations

import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from clients.cost_details import TRANSFER_BYTES, _parts, download_range, request_report


class Response(io.BytesIO):
    def __init__(self, data: bytes, status=200, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


def test_report_preserves_manifest_and_retries_without_sleeping():
    pending = Response(b'{"status":"Running"}', 202, {
        "Location": "/subscriptions/s/providers/Microsoft.CostManagement/operationResults/id",
        "Retry-After": "45",
    })
    with patch("clients.cost_details.urllib.request.urlopen", return_value=pending) as send:
        result = request_report("/subscriptions/s", "token", "2026-11-01", "2026-11-30", "AmortizedCost")
    body = json.loads(send.call_args.args[0].data)
    assert body["metric"] == "AmortizedCost"
    assert body["timePeriod"] == {"start": "2026-11-01", "end": "2026-11-30"}
    assert result["status"] == "pending"
    assert result["retryAfter"] == 45
    with patch("clients.cost_details.urllib.request.urlopen", side_effect=urllib.error.HTTPError(
        "https://management.azure.com", 429, "throttled", {"Retry-After": "120"}, None,
    )):
        assert request_report("/subscriptions/s", "token", "a", "b", "AmortizedCost") == {
            "status": "throttled", "retryAfter": 120,
        }


def test_manifest_checks_sizes_and_download_origin():
    blob = {"blobLink": "https://report.blob.core.windows.net/data?sig=secret", "byteCount": 3}
    payload = {"manifest": {"dataFormat": "Csv", "compressData": False,
                            "blobCount": 1, "byteCount": 3, "blobs": [blob]}}
    assert _parts(payload)[0]["bytes"] == 3
    payload["manifest"]["byteCount"] = 4
    with pytest.raises(ValueError, match="byte count"):
        _parts(payload)
    payload["manifest"]["byteCount"] = 3
    blob["blobLink"] = "https://localhost/data"
    with pytest.raises(ValueError, match="origin"):
        _parts(payload)


def test_report_accepts_empty_202_with_polling_location():
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(b"", 202, {
        "Location": "/providers/Microsoft.CostManagement/operationResults/id",
        "Retry-After": "30",
    })):
        result = request_report("/subscriptions/s", "token", "2026-11-01", "2026-11-30", "AmortizedCost")
    assert result == {
        "status": "pending", "retryAfter": 30,
        "pollUrl": "https://management.azure.com/providers/Microsoft.CostManagement/operationResults/id",
    }


def test_download_is_bounded_and_validates_range_and_etag():
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(
        b"abc", 206, {"Content-Range": "bytes 0-2/3", "ETag": '"source"'},
    )) as send:
        result = download_range("https://report.blob.core.windows.net/data", 0, 3)
    assert result["data"] == b"abc"
    assert send.call_args.args[0].get_header("Range") == "bytes=0-2"
    assert send.call_args.args[0].get_header("Authorization") is None
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(
        b"never read", 200, {"ETag": '"source"'},
    )):
        with pytest.raises(ValueError, match="does not support"):
            download_range("https://report.blob.core.windows.net/data", 0, TRANSFER_BYTES + 1)
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(
        b"abc", 206, {"Content-Range": "bytes 0-2/3", "ETag": '"changed"'},
    )):
        with pytest.raises(ValueError, match="changed"):
            download_range("https://report.blob.core.windows.net/data", 0, 3, '"source"')


def test_download_errors_do_not_expose_signed_url():
    url = "https://report.blob.core.windows.net/data?sig=secret"
    with patch("clients.cost_details.urllib.request.urlopen", side_effect=urllib.error.HTTPError(
        url, 403, url, {}, None,
    )):
        result = download_range(url, 0, 3)
    assert result == {"status": "error", "error": "Cost Details HTTP 403."}
