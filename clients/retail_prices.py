"""VM meters of the public Azure price list. It needs no credential and receives only region names.

Every function makes one attempt. Durable owns throttling.
"""
from __future__ import annotations

import gzip
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zlib

from ._http import TRANSIENT_STATUS_CODES, retry_after_seconds

_HOST = "prices.azure.com"
# Only the preview version returns savings plans.
_API_VERSION = "2023-01-01-preview"
_RETRY_HEADER = "x-ms-ratelimit-retailprices-retry-after"
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_NO_ANSWER = {"status": "throttled", "retryAfter": 30, "noAnswer": True}
# Azure leaves out most rows we don't need. The rules of the service don't rely on it.
_FILTER = (
    "serviceName eq 'Virtual Machines' and armRegionName eq '{region}'"
    " and (priceType eq 'Consumption' or priceType eq 'Reservation')"
    " and contains(productName,'Windows') eq false and contains(meterName,'Spot') eq false"
    " and contains(meterName,'Low Priority') eq false"
)


def _first_url(region: str) -> str:
    if not re.fullmatch(r"[a-z0-9]+", region):
        raise ValueError("Invalid Azure region name.")
    query = urllib.parse.urlencode({
        "api-version": _API_VERSION, "currencyCode": "'USD'", "$filter": _FILTER.format(region=region),
    })
    return f"https://{_HOST}/api/retail/prices?{query}"


def _next_url(link: object) -> str | None:
    if not link:
        return None
    parsed = urllib.parse.urlsplit(str(link))
    if parsed.scheme != "https" or parsed.hostname != _HOST or parsed.port not in (None, 443):
        raise ValueError("The public price list returned an unexpected next page.")
    query = {**dict(urllib.parse.parse_qsl(parsed.query)), "api-version": _API_VERSION}
    return parsed._replace(query=urllib.parse.urlencode(query)).geturl()


def fetch_vm_meters_page(region: str, url: str | None = None) -> dict:
    """One page of the VM prices of a region, and the URL of the next one."""
    request = urllib.request.Request(url or _first_url(region), headers={
        "Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "az-capacity",
    })
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
            compressed = (response.headers.get("Content-Encoding") or "").lower() == "gzip"
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError("The public price list returned a page that is too large.")
        raw = gzip.decompress(raw) if compressed else raw
    except urllib.error.HTTPError as exc:
        if exc.code not in TRANSIENT_STATUS_CODES:
            return {"status": "error", "error": f"Public price list HTTP {exc.code}."}
        asked = retry_after_seconds({"Retry-After": exc.headers.get(_RETRY_HEADER)}, 30)
        wait = {"status": "throttled", "retryAfter": max(asked, retry_after_seconds(exc.headers, 30))}
        return wait if exc.code == 429 else {**wait, "noAnswer": True}
    except (OSError, http.client.HTTPException, EOFError, zlib.error):
        # Includes answers cut by a lost connection.
        return dict(_NO_ANSWER)
    try:
        body = json.loads(raw)
    except ValueError:
        return dict(_NO_ANSWER)
    if not isinstance(body, dict) or not isinstance(body.get("Items"), list):
        raise ValueError("The public price list returned an unexpected answer.")
    return {"status": "ok", "items": body["Items"], "nextUrl": _next_url(body.get("NextPageLink"))}
