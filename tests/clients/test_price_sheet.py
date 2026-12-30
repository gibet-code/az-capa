from __future__ import annotations

import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from clients.price_sheet import latest_ea_month, request_report

EA = {"scope": "/providers/Microsoft.Billing/billingAccounts/123", "agreementType": "EnterpriseAgreement"}
MCA = {"scope": "/providers/Microsoft.Billing/billingAccounts/a:b_2019-05-31/billingProfiles/P-1",
       "agreementType": "MicrosoftCustomerAgreement"}
LINK = "https://report.blob.core.windows.net/sheet.zip?sig=secret"


class Response(io.BytesIO):
    def __init__(self, body=None, status=200, headers=None):
        super().__init__(b"" if body is None else json.dumps(body).encode())
        self.status, self.headers = status, headers or {}


def _http(*responses):
    return patch("clients.price_sheet.urllib.request.urlopen", side_effect=list(responses))


def _size():
    return Response(status=206, headers={"Content-Range": "bytes 0-0/252", "ETag": '"e"'})


def _error(code, headers=None):
    return urllib.error.HTTPError(LINK, code, LINK, headers or {}, None)


@pytest.mark.parametrize("source,path,finished", [
    (EA, "/billingAccounts/123/billingPeriods/202612/providers", {"properties": {"downloadUrl": LINK}}),
    (MCA, "/billingAccounts/a%3Ab_2019-05-31/billingProfiles/P-1/providers",
     {"publishedEntity": {"properties": {"downloadUrl": LINK}}, "errorMessage": None}),
])
def test_report_is_requested_polled_and_measured(source, path, finished):
    accepted = Response(status=202, headers={"Location": "/poll/1", "Retry-After": "60"})
    with _http(accepted) as send:
        pending = request_report(source, "2026-12", "token")
    request = send.call_args.args[0]
    assert request.method == "POST" and path in request.full_url
    assert ("format=csv" in request.full_url) == (source is MCA)
    assert pending == {"status": "pending", "pollUrl": "https://management.azure.com/poll/1", "retryAfter": 60}
    with _http(Response(finished), _size()) as send:
        assert request_report(source, "2026-12", "token", pending["pollUrl"]) == {
            "status": "ok", "url": LINK, "bytes": 252, "etag": '"e"',
        }
    # The token never reaches the storage of the report.
    assert send.call_args_list[0].args[0].get_header("Authorization") == "Bearer token"
    assert send.call_args_list[1].args[0].get_header("Authorization") is None


def test_longest_requested_delay_is_followed_and_never_below_ten_seconds():
    slow = {"Location": "/poll", "Retry-After": "5",
            "x-ms-ratelimit-microsoft.costmanagement-tenant-retry-after": "90"}
    with _http(Response(status=202, headers=slow)):
        assert request_report(EA, "2026-12", "token")["retryAfter"] == 90
    with _http(Response(status=202, headers={"Location": "/poll", "Retry-After": "1"})):
        assert request_report(EA, "2026-12", "token")["retryAfter"] == 10
    with _http(_error(429, {"Retry-After": "120"})):
        assert request_report(EA, "2026-12", "token") == {"status": "throttled", "retryAfter": 120}


@pytest.mark.parametrize("failure", [_error(503), TimeoutError()])
def test_a_timeout_or_server_error_is_not_reported_as_a_limit(failure):
    with _http(failure):
        assert request_report(EA, "2026-12", "token") == {"status": "throttled", "retryAfter": 30, "noAnswer": True}


def test_a_link_with_spaces_is_encoded_not_refused_with_its_signature():
    link = "https://report.blob.core.windows.net/c/Price Sheet.zip?sig=a%2Fb%3D"
    with _http(Response({"properties": {"downloadUrl": link}}), _size()) as send:
        report = request_report(EA, "2026-12", "token", "https://management.azure.com/poll")
    assert report["url"] == send.call_args.args[0].full_url == link.replace(" ", "%20")


def test_failures_never_expose_a_signed_url():
    with _http(_error(403)):
        assert request_report(EA, "2026-12", "token") == {"status": "error", "error": "Price sheet HTTP 403."}
    with _http(Response({"status": "Failed", "error": {"message": LINK}})):
        assert "secret" not in str(request_report(EA, "2026-12", "token", "https://management.azure.com/poll"))


@pytest.mark.parametrize("response", [
    Response({"properties": {"downloadUrl": "https://example.com/sheet.zip"}}),
    Response({"status": "Completed"}),
    Response({}),
    Response({"status": "Mysterious"}, 202, {"Location": "/poll"}),
])
def test_unexpected_answers_fail(response):
    with _http(response), pytest.raises(ValueError):
        request_report(EA, "2026-12", "token", "https://management.azure.com/poll")
    with pytest.raises(ValueError, match="origin"):
        request_report(EA, "2026-12", "token", "https://example.com/poll")


def test_latest_ea_month_reads_every_page():
    with _http(Response({"value": [{"name": "202611"}], "nextLink": "https://management.azure.com/next"}),
               Response({"value": [{"name": "202612"}, {"name": "202601"}]})):
        assert latest_ea_month(EA["scope"], "token") == {"status": "ok", "month": "2026-12"}
    for body in ({"value": []}, {"value": [{"name": "December"}]}):
        with _http(Response(body)), pytest.raises(ValueError, match="billing periods"):
            latest_ea_month(EA["scope"], "token")
