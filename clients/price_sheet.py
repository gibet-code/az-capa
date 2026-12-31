"""Price sheet requests for EA billing accounts and MCA billing profiles.

Every function makes one attempt. Durable owns polling and throttling.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from .billing_reports import (
    ARM, NETWORK_ERRORS, NO_ANSWER, arm_url, check_download_url, download_size, http_failure, retry_after,
)

_API_VERSION = "2026-06-01"
_PERIODS_API_VERSION = "2022-10-01-privatepreview"
_REPORT = "Price sheet"
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_RUNNING = {"", "running", "inprogress", "notstarted", "accepted"}


def _send(method: str, url: str, token: str):
    request = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json",
    })
    return urllib.request.urlopen(request, timeout=120)


def _json(response) -> dict:
    raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("The price sheet response exceeds the 8 MiB limit.")
    body = json.loads(raw) if raw.strip() else {}
    if not isinstance(body, dict):
        raise ValueError("Unexpected price sheet response.")
    return body


def latest_ea_month(scope: str, token: str) -> dict:
    """Latest billing period of an EA account. Earlier ones have no reservation prices."""
    url = f"{ARM}{urllib.parse.quote(scope, safe='/')}/billingPeriods?api-version={_PERIODS_API_VERSION}"
    names, seen = [], set()
    try:
        while url:
            url = arm_url(url)
            if url in seen:
                raise ValueError("Azure returned a repeated page of billing periods.")
            seen.add(url)
            with _send("GET", url, token) as response:
                body = _json(response)
            names += [str(item.get("name")) for item in body.get("value") or []]
            url = body.get("nextLink")
    except urllib.error.HTTPError as exc:
        return http_failure(exc, "Billing periods")
    except NETWORK_ERRORS:
        return dict(NO_ANSWER)
    if not names or not all(re.fullmatch(r"20\d{2}(0[1-9]|1[0-2])", name) for name in names):
        raise ValueError("Azure returned missing or invalid EA billing periods.")
    latest = max(names)
    return {"status": "ok", "month": f"{latest[:4]}-{latest[4:]}"}


def request_report(source: dict, month: str, token: str, poll_url: str | None = None) -> dict:
    """Ask for a price sheet, or check whether it is ready.

    ``ok`` gives the signed ``url`` and size of a ZIP of CSV files. EA returns the sheet of
    ``month``. MCA returns the current one, whatever the month.
    """
    method, url = "GET", poll_url
    if url is None:
        scope = urllib.parse.quote(source["scope"], safe="/")
        ea = source["agreementType"] == "EnterpriseAgreement"
        period = f"/billingPeriods/{month.replace('-', '')}" if ea else ""
        # MCA answers with JSON files unless CSV is requested.
        url = (f"{ARM}{scope}{period}/providers/Microsoft.CostManagement/pricesheets/default/download"
               f"?api-version={_API_VERSION}{'' if ea else '&format=csv'}")
        method = "POST"
    try:
        with _send(method, arm_url(url), token) as response:
            body, headers, code = _json(response), response.headers, response.status
    except urllib.error.HTTPError as exc:
        return http_failure(exc, _REPORT)
    except NETWORK_ERRORS:
        return dict(NO_ANSWER)
    status = str(body.get("status") or "").lower()
    properties = body.get("properties") or {}
    # MCA puts the finished report under publishedEntity.
    published = (body.get("publishedEntity") or {}).get("properties") or {}
    if status in {"failed", "canceled", "cancelled"} or body.get("errorMessage") or body.get("error"):
        return {"status": "error", "error": "Azure could not prepare the price sheet."}
    link = body.get("downloadUrl") or properties.get("downloadUrl") or published.get("downloadUrl")
    if link:
        link = check_download_url(link)
        size = download_size(link, _REPORT)
        return {**size, "url": link} if size["status"] == "ok" else size
    if status not in _RUNNING or method == "GET" and code == 200 and not status:
        raise ValueError("Azure finished the price sheet without a download URL.")
    location = headers.get("Location") or headers.get("Azure-AsyncOperation") or poll_url
    if not location:
        raise ValueError("Azure did not say where to check the price sheet.")
    return {"status": "pending", "pollUrl": arm_url(location), "retryAfter": max(10, retry_after(headers, 10))}
