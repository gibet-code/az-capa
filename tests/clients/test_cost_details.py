from __future__ import annotations

import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from clients.billing_reports import TRANSFER_BYTES, download_range
from clients.cost_details import _parts, request_report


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


@pytest.mark.parametrize("profile", ["", "/billingProfiles/PROFILE-EXAMPLE"])
@pytest.mark.parametrize("encoded_context", [False, True])
def test_report_uses_reference_api_and_encodes_billing_identifiers(profile, encoded_context):
    scope = "/providers/Microsoft.Billing/billingAccounts/account:tenant_2020-01-01" + profile
    encoded_scope = "/providers/Microsoft.Billing/billingAccounts/account%3Atenant_2020-01-01" + profile
    payload = {"status": "Completed", "manifest": {
        "requestContext": {"requestScope": encoded_scope if encoded_context else scope, "requestBody": {
            "metric": "AmortizedCost", "timePeriod": {"start": "2026-11-01", "end": "2026-11-30"},
        }},
        "dataFormat": "Csv", "compressData": False, "blobCount": 0, "byteCount": 0, "blobs": [],
    }}
    with patch("clients.cost_details.urllib.request.urlopen",
               return_value=Response(json.dumps(payload).encode())) as send:
        result = request_report(scope, "token", "2026-11-01", "2026-11-30", "AmortizedCost")
    request = send.call_args.args[0]
    assert request.full_url == (
        "https://management.azure.com" + encoded_scope
        + "/providers/Microsoft.CostManagement/generateCostDetailsReport?api-version=2026-08-01"
    )
    assert request.method == "POST"
    assert result == {"status": "ok", "parts": []}


def test_report_preserves_encoded_polling_url():
    poll_url = (
        "https://management.azure.com/providers/Microsoft.CostManagement/operationResults/example"
        "?api-version=2026-08-01&token=a%2Fb%3Ac"
    )
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(
        b'{"status":"Running"}', 202,
    )) as send:
        result = request_report("/providers/Microsoft.Billing/billingAccounts/account:tenant", "token",
                                "2026-11-01", "2026-11-30", "AmortizedCost", poll_url)
    assert send.call_args.args[0].full_url == poll_url
    assert send.call_args.args[0].method == "GET"
    assert result["pollUrl"] == poll_url


@pytest.mark.parametrize("poll_url", [None, "https://management.azure.com/synthetic-operation"])
def test_report_rejects_bare_204_without_verified_manifest(poll_url):
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(b"", 204)):
        with pytest.raises(ValueError, match="HTTP 204.*manifest"):
            request_report("/providers/Microsoft.Billing/billingAccounts/example", "token",
                           "2026-11-01", "2026-11-30", "AmortizedCost", poll_url)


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
    assert result == {"status": "error", "error": "Billing report download HTTP 403."}


@pytest.mark.parametrize("status", ["Completed", "NoDataFound"])
@pytest.mark.parametrize("field,value", [
    ("metric", "ActualCost"),
    ("timePeriod", {"start": "2026-11-02", "end": "2026-11-30"}),
    ("timePeriod", {"start": "2026-11-01T00:00:01", "end": "2026-11-30"}),
    ("timePeriod", {"start": "2026-11-01T00:00:00+01:00", "end": "2026-11-30"}),
])
def test_completed_report_rejects_mismatched_cost_basis_and_coverage(status, field, value):
    body = {"metric": "AmortizedCost", "timePeriod": {"start": "2026-11-01", "end": "2026-11-30"}}
    body[field] = value
    payload = {"status": status, "manifest": {
        "requestContext": {"requestScope": "/providers/Microsoft.Billing/billingAccounts/example", "requestBody": body},
        "dataFormat": "Csv", "compressData": False, "blobCount": 0, "byteCount": 0, "blobs": [],
    }}
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(json.dumps(payload).encode())):
        with pytest.raises(ValueError, match="coverage"):
            request_report("/providers/Microsoft.Billing/billingAccounts/example", "token",
                           "2026-11-01", "2026-11-30", "AmortizedCost")


@pytest.mark.parametrize("status,bytes_expected,blob_count", [
    ("NoDataFound", 0, 0), ("NoDataFound", 0, 1), ("Completed", 3, 1),
])
@pytest.mark.parametrize("suffix", ["T00:00:00", "T00:00:00.0000000Z", "T00:00:00+00:00"])
def test_terminal_reports_validate_timestamp_coverage_and_skip_empty_downloads(status, bytes_expected, blob_count, suffix):
    scope = "/providers/Microsoft.Billing/billingAccounts/example"
    payload = {"status": status, "manifest": {
        "requestContext": {"requestScope": scope, "requestBody": {
            "metric": "AmortizedCost", "billingPeriod": None, "invoiceId": None,
            "timePeriod": {"start": "2026-11-01" + suffix, "end": "2026-11-30" + suffix},
        }},
        "dataFormat": "Csv", "compressData": False, "blobCount": blob_count, "byteCount": bytes_expected,
        "blobs": [{"blobLink": "https://report.blob.core.windows.net/empty?sig=synthetic", "byteCount": bytes_expected}
                  for _ in range(blob_count)],
    }}
    with patch("clients.cost_details.urllib.request.urlopen", return_value=Response(json.dumps(payload).encode())) as send:
        result = request_report(scope, "token", "2026-11-01", "2026-11-30", "AmortizedCost",
                                "/providers/Microsoft.CostManagement/costDetailsOperationResults/example")
    assert send.call_count == 1
    assert send.call_args.args[0].method == "GET"
    assert result["status"] == "ok"
    assert len(result["parts"]) == (1 if bytes_expected else 0)


@pytest.mark.parametrize("status,size,error", [
    ("NoDataFound", 3, "nonempty"),
    ("Completed", 0, "invalid size"),
    ("NoDataFound", -1, "invalid size"),
])
def test_empty_status_does_not_allow_contradictory_or_invalid_parts(status, size, error):
    payload = {"status": status, "manifest": {
        "dataFormat": "Csv", "compressData": False, "blobCount": 1, "byteCount": size,
        "blobs": [{"blobLink": "https://report.blob.core.windows.net/data", "byteCount": size}],
    }}
    with pytest.raises(ValueError, match=error):
        _parts(payload)
