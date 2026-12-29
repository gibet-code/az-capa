"""Running instance counts from Azure Monitor platform metrics."""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import date, datetime, timedelta

from ._http import TRANSIENT_STATUS_CODES, azure_error_detail, retry_after_seconds

SCOPE = "https://metrics.monitor.azure.com/.default"
MAX_BATCH = 50
INTERVAL_MINUTES = 5
_BINS = 24 * 60 // INTERVAL_MINUTES
_ATTEMPTS = 4
_REGION = re.compile(r"[a-z0-9]+")


class MetricsError(RuntimeError):
    def __init__(self, status: int | None, message: str) -> None:
        self.status = status
        super().__init__(message)


def _post(url: str, token: str, body: dict) -> dict:
    data = json.dumps(body).encode()
    for attempt in range(1, _ATTEMPTS + 1):
        request = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            if exc.code not in TRANSIENT_STATUS_CODES or attempt == _ATTEMPTS:
                raise MetricsError(exc.code, azure_error_detail(exc.read())) from exc
            delay = retry_after_seconds(exc.headers, 2 ** attempt)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == _ATTEMPTS:
                raise MetricsError(None, "Azure Monitor could not be reached.") from exc
            delay = 2 ** attempt
        time.sleep(min(delay, 30))
    raise AssertionError("unreachable")


def get_running_counts(
    token: str, subscription_id: str, region: str, namespace: str, resource_ids: Sequence[str],
    start: date, end: date,
) -> dict[str, dict[date, list[float]]]:
    """Average instances running per five minutes, for each day and resource.

    Resources share one subscription, region and type. Every reporting instance
    counts, whatever its value: one shut down from inside reports 0 but is still
    allocated. Deleted scale sets are answered too, unlike on the per-resource
    API. Resources without usable metrics are left out.
    """
    if not _REGION.fullmatch(region):
        raise ValueError(f"Invalid Azure region: {region!r}")
    if len(resource_ids) > MAX_BATCH:
        raise ValueError(f"At most {MAX_BATCH} resources can be read at once.")
    query = urllib.parse.urlencode({
        "api-version": "2023-10-01", "metricnamespace": namespace, "metricnames": "VmAvailabilityMetric",
        "aggregation": "Count", "interval": f"PT{INTERVAL_MINUTES}M",
        "starttime": f"{start.isoformat()}T00:00:00Z", "endtime": f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z",
    })
    payload = _post(
        f"https://{region}.metrics.monitor.azure.com/subscriptions/{urllib.parse.quote(subscription_id, safe='')}"
        f"/metrics:getBatch?{query}", token, {"resourceids": list(resource_ids)},
    )
    result: dict[str, dict[date, list[float]]] = {}
    for item in payload["values"]:
        metric = next(iter(item.get("value") or []), None)
        if metric is None or metric.get("errorCode", "Success") != "Success":
            continue
        days = {start + timedelta(days=index): [0.0] * _BINS for index in range((end - start).days + 1)}
        for series in metric.get("timeseries") or []:
            for point in series.get("data") or []:
                if point.get("count"):
                    stamp = datetime.fromisoformat(point["timeStamp"])
                    if stamp.date() in days:
                        # Each instance reports once per minute.
                        days[stamp.date()][(stamp.hour * 60 + stamp.minute) // INTERVAL_MINUTES] += (
                            point["count"] / INTERVAL_MINUTES
                        )
        # Without a single point, metrics are missing rather than showing a stopped resource.
        if any(any(bins) for bins in days.values()):
            result[item["resourceid"].lower()] = days
    return result
