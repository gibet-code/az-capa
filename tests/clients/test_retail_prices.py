from __future__ import annotations

import gzip
import http.client
import io
import json
import urllib.error
import urllib.parse
from unittest.mock import patch

import pytest

from clients.retail_prices import fetch_vm_meters_page

NEXT = "https://prices.azure.com:443/api/retail/prices?$filter=x&$skip=1000"


class Response(io.BytesIO):
    def __init__(self, body, *, compressed=False):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        super().__init__(gzip.compress(raw) if compressed else raw)
        self.headers = {"Content-Encoding": "gzip"} if compressed else {}


def _http(answer):
    return patch("clients.retail_prices.urllib.request.urlopen", side_effect=[answer])


@pytest.mark.parametrize("compressed", [False, True])
def test_page_and_next_page_keep_the_version_that_returns_savings_plans(compressed):
    with _http(Response({"Items": [{"meterId": "m"}], "NextPageLink": NEXT}, compressed=compressed)) as send:
        page = fetch_vm_meters_page("westeurope")
    assert page["items"] == [{"meterId": "m"}]
    request = send.call_args.args[0]
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
    assert "armRegionName eq 'westeurope'" in query["$filter"][0]
    assert not request.has_header("Authorization")
    following = urllib.parse.parse_qs(urllib.parse.urlsplit(page["nextUrl"]).query)
    assert (following["$skip"], following["api-version"]) == (["1000"], query["api-version"])
    with _http(Response({"Items": [], "NextPageLink": None})) as send:
        assert fetch_vm_meters_page("westeurope", page["nextUrl"])["nextUrl"] is None
    assert send.call_args.args[0].full_url == page["nextUrl"]


@pytest.mark.parametrize("failure,expected", [
    (urllib.error.HTTPError(NEXT, 429, "", {"x-ms-ratelimit-retailprices-retry-after": "60"}, None),
     {"status": "throttled", "retryAfter": 60}),
    (urllib.error.HTTPError(NEXT, 503, "", {}, None), {"status": "throttled", "retryAfter": 30, "noAnswer": True}),
    (urllib.error.HTTPError(NEXT, 400, "", {}, None), {"status": "error", "error": "Public price list HTTP 400."}),
    (TimeoutError(), {"status": "throttled", "retryAfter": 30, "noAnswer": True}),
    (ConnectionResetError(), {"status": "throttled", "retryAfter": 30, "noAnswer": True}),
    (http.client.IncompleteRead(b""), {"status": "throttled", "retryAfter": 30, "noAnswer": True}),
])
def test_refusals_and_lost_connections_are_waits(failure, expected):
    with _http(failure):
        assert fetch_vm_meters_page("westeurope") == expected


def test_a_truncated_answer_is_asked_again():
    cut = Response({"Items": [{"meterId": "m" * 500}]}, compressed=True)
    cut.truncate(40)
    for answer in (cut, Response(b'{"Items": [')):
        with _http(answer):
            assert fetch_vm_meters_page("westeurope")["noAnswer"]


def test_unexpected_answers_fail():
    for answer in ({"Items": None}, {"Items": [], "NextPageLink": "https://example.com/next"}):
        with _http(Response(answer)), pytest.raises(ValueError, match="unexpected"):
            fetch_vm_meters_page("westeurope")
    with pytest.raises(ValueError, match="region"):
        fetch_vm_meters_page("west europe' or 1 eq 1")
