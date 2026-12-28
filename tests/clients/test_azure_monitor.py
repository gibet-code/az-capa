from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from datetime import date
from unittest.mock import patch

import pytest

from clients.azure_monitor import MetricsError, get_running_counts

DAYS = (date(2026, 11, 1), date(2026, 11, 2))
SCALE_SET = "/subscriptions/s/resourceGroups/RG/providers/Microsoft.Compute/virtualMachineScaleSets/A"


def item(resource_id, *points, **metric):
    return {"resourceid": resource_id, "value": [{"timeseries": [{"data": [
        {"timeStamp": stamp, **({} if count is None else {"count": count})} for stamp, count in points
    ]}], **metric}]}


def read(values, **options):
    response = io.BytesIO(json.dumps({"values": values}).encode())
    with patch("clients.azure_monitor.urllib.request.urlopen", return_value=response) as send:
        result = get_running_counts("token", "s", "westeurope", "microsoft.compute/virtualmachinescalesets",
                                    [SCALE_SET], *DAYS, **options)
    return result, send.call_args.args[0]


def test_counts_reporting_instances_per_interval_from_one_unsplit_series():
    result, request = read([item(
        SCALE_SET, ("2026-11-01T00:00:00Z", 35), ("2026-11-01T00:05:00Z", 12), ("2026-11-01T00:10:00Z", None),
        ("2026-11-02T23:55:00Z", 5), ("2026-11-03T00:00:00Z", 5),
    )])
    counts = result[SCALE_SET.lower()]
    assert set(counts) == set(DAYS) and all(len(values) == 288 for values in counts.values())
    assert counts[DAYS[0]][:4] == [7., 2.4, 0., 0.]
    assert counts[DAYS[1]][-1] == 1. and sum(counts[DAYS[1]]) == 1.
    url = urllib.parse.urlsplit(request.full_url)
    query = dict(urllib.parse.parse_qsl(url.query))
    assert url.netloc == "westeurope.metrics.monitor.azure.com" and url.path == "/subscriptions/s/metrics:getBatch"
    assert (query["aggregation"], query["interval"]) == ("Count", "PT5M") and "filter" not in query
    assert (query["starttime"], query["endtime"]) == ("2026-11-01T00:00:00Z", "2026-11-03T00:00:00Z")
    assert json.loads(request.data) == {"resourceids": [SCALE_SET]}


def test_a_resource_without_metrics_is_missing_not_stopped():
    result, _ = read([item(SCALE_SET, errorCode="InternalError"), item("/other", ("2026-11-01T00:00:00Z", 5)),
                      {"resourceid": "/none", "value": []}, {"resourceid": "/empty", "value": [{"timeseries": []}]},
                      item("/blank", ("2026-11-01T00:00:00Z", None))])
    assert set(result) == {"/other"}


def failure(status, headers=None):
    return urllib.error.HTTPError("https://x", status, "error", headers or {}, io.BytesIO(b'{"error":{"code":"C"}}'))


def test_transient_errors_are_retried_and_denials_are_not():
    call = ("token", "s", "westeurope", "n", [SCALE_SET], *DAYS)
    with patch("clients.azure_monitor.time.sleep") as sleep, patch(
        "clients.azure_monitor.urllib.request.urlopen",
        side_effect=[failure(429, {"Retry-After": "3"}), io.BytesIO(b'{"values":[]}')],
    ):
        assert get_running_counts(*call) == {}
        sleep.assert_called_once_with(3)
    with patch("clients.azure_monitor.urllib.request.urlopen", side_effect=failure(403)) as send:
        with pytest.raises(MetricsError) as error:
            get_running_counts(*call)
        assert error.value.status == 403 and send.call_count == 1


@pytest.mark.parametrize("region,ids", [("evil.example/", [SCALE_SET]), ("westeurope", [SCALE_SET] * 51)])
def test_unsafe_region_and_oversized_batches_are_refused(region, ids):
    with patch("clients.azure_monitor.urllib.request.urlopen") as send, pytest.raises(ValueError):
        get_running_counts("token", "s", region, "n", ids, *DAYS)
    send.assert_not_called()
