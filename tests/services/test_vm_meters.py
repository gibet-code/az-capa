from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services import vm_meters
from services.vm_meter_reader import VmMeter, VmMeterReader
from services.vm_meters import VmMetersPipeline, find_meters, reduce_items
from storage.vm_meter_store import PREFIX, VmMeterStore
from tests.storage._fake_container import FakeContainer

NOW = datetime(2026, 12, 30, 8, tzinfo=timezone.utc)


def _item(size="Standard_D4s_v5", meter="M1", kind="Consumption", **values):
    return {
        "armSkuName": size, "meterId": meter, "type": kind, "serviceName": "Virtual Machines", "armRegionName": "westeurope",
        "productName": "Virtual Machines Dsv5 Series", "meterName": "D4s v5", "unitOfMeasure": "1 Hour",
        "tierMinimumUnits": 0.0, **values,
    }


def _plans(*terms):
    return {"savingsPlan": [{"term": term, "unitPrice": .1} for term in terms]}


def _meters(*items):
    return find_meters(reduce_items(items, "westeurope"))


def test_linux_meter_and_offered_commitments():
    assert _meters(
        _item(**_plans("3 Years", "1 Year")), _item(kind="Reservation", reservationTerm="3 Years"),
        _item(kind="Reservation", reservationTerm="5 Years"),
        _item(kind="Reservation", reservationTerm="1 Year", meter="other"),
    ) == {"standard_d4s_v5": {"meterId": "m1", "offers": ["ri3y", "sp1y", "sp3y"]}}


@pytest.mark.parametrize("values", [
    {"productName": "Virtual Machines Dsv5 Series Windows"}, {"productName": "Dsv5 Series Cloud Services"},
    {"productName": "Dsv5 Series CloudServices"}, {"meterName": "D4s v5 Spot"}, {"meterName": "D4s v5 Low Priority"},
    {"unitOfMeasure": "1 Month"}, {"tierMinimumUnits": 10.0}, {"armRegionName": "northeurope"}, {"armSkuName": ""},
    {"serviceName": "Virtual Machines Licenses"}, {"type": "DevTestConsumption"},
])
def test_other_prices_never_give_a_meter(values):
    assert _meters(_item(meter="other", **values)) == {}
    assert _meters(_item(), _item(meter="other", **values))["standard_d4s_v5"]["meterId"] == "m1"


def test_a_size_with_several_meters_has_none():
    assert _meters(_item(), _item(meter="m2"))["standard_d4s_v5"] == {"meterId": None, "offers": []}


@pytest.fixture
def world(monkeypatch):
    store = VmMeterStore()
    store._cached_container = FakeContainer()
    regions, answers, requests = ["northeurope", "westeurope"], [], []

    def fetch(region, url):
        requests.append((region, url))
        return answers.pop(0)

    monkeypatch.setattr(vm_meters.client, "fetch_vm_meters_page", fetch)
    monkeypatch.setattr(vm_meters, "_now", lambda: NOW)
    return VmMetersPipeline(store, regions=lambda: {"status": "ok", "regions": regions}), store, answers, requests


def _page(*items, following=None):
    return {"status": "ok", "items": list(items), "nextUrl": following}


def _step(pipeline, run_id="one"):
    return pipeline.step({"runId": run_id, "region": "westeurope"})


def test_region_is_published_after_its_last_page_and_a_wait_repeats_one_page_only(world):
    pipeline, store, answers, requests = world
    wait = {"status": "throttled", "retryAfter": 60}
    answers += [_page(_item(), following="page2"), wait, _page(_item(kind="Reservation", reservationTerm="1 Year"))]
    assert _step(pipeline) == {"status": "ok", "done": False, "pages": 1}
    reader = VmMeterReader(store)
    assert reader.read({("Standard_D4s_v5", "WestEurope")}).missing_regions == {"westeurope"}
    assert _step(pipeline) == wait
    assert _step(pipeline) == {"status": "ok", "done": True, "sizes": 1}
    assert [url for _, url in requests] == [None, "page2", "page2"]
    found = reader.read({("Standard_D4s_v5", "WestEurope"), ("Standard_New", "westeurope"), ("Standard_D4s_v5", "northeurope")})
    assert found.get("standard_d4s_v5", "westeurope") == VmMeter("m1", frozenset({"ri1y"}))
    assert found.get("Standard_New", "westeurope") is None
    assert found.collected_at == {"westeurope": NOW} and found.missing_regions == {"northeurope"}
    pipeline.cleanup({})
    assert set(store.container().blobs) == {PREFIX + "current.json", PREFIX + "regions/westeurope/one.json"}


def test_interrupted_run_keeps_previous_meters_and_the_next_one_starts_the_region_again(world):
    pipeline, store, answers, requests = world
    answers += [_page(_item()), _page(_item(meter="new"), following="page2"), _page(_item(meter="m3")), _page()]
    _step(pipeline)
    _step(pipeline, "interrupted")
    read = lambda: VmMeterReader(store).read({("standard_d4s_v5", "westeurope")}).get("standard_d4s_v5", "westeurope").meter_id
    assert read() == "m1"
    _step(pipeline, "next")
    assert requests[-1] == ("westeurope", None) and read() == "m3"
    assert _step(pipeline, "empty")["status"] == "error"
    assert read() == "m3"


def test_a_repeated_page_stops_the_region(world):
    pipeline, _, answers, _ = world
    answers += [_page(_item(), following="page2"), _page(_item(), following="page2")]
    _step(pipeline)
    with pytest.raises(ValueError, match="repeated"):
        _step(pipeline)


def test_scheduled_runs_read_regions_after_a_week_and_missing_ones_first(world, monkeypatch):
    pipeline, _, answers, _ = world
    plan = lambda trigger: pipeline.resolve_plan({"trigger": trigger})["regions"]
    assert plan("scheduled") == ["northeurope", "westeurope"]
    answers.append(_page(_item()))
    _step(pipeline)
    assert plan("scheduled") == ["northeurope"]
    assert plan("manual") == ["northeurope", "westeurope"]
    # Read a few minutes after the hour of the check: still due on the same day of the next week.
    monkeypatch.setattr(vm_meters, "_now", lambda: NOW + timedelta(days=7, minutes=-10))
    assert plan("scheduled") == ["northeurope", "westeurope"]


def test_every_region_is_read_whatever_the_scope_and_azure_answers_without_a_location_reference(monkeypatch):
    monkeypatch.setenv("SCOPE_LOCATIONS", "westeurope")
    monkeypatch.setattr(vm_meters.reference_store, "open_snapshot", lambda kind: {"values": {"westus": {}, "eastus": {}}})
    assert vm_meters._regions() == {"status": "ok", "regions": ["eastus", "westus"]}
    # A new installation has no location reference yet.
    monkeypatch.setattr(vm_meters.reference_store, "open_snapshot", lambda kind: None)
    for answer, expected in (
        ({"status": "ok", "values": {"uksouth": {}}}, {"status": "ok", "regions": ["uksouth"]}),
        ({"status": "throttled", "retryAfter": 60}, {"status": "throttled", "retryAfter": 60}),
        ({"status": "transient", "retryAfter": 5, "error": "x"}, {"status": "throttled", "retryAfter": 30, "noAnswer": True}),
        ({"status": "error", "error": "x"}, {"status": "error", "error": "The list of Azure regions is not available."}),
        ({"status": "ok", "values": {}}, {"status": "error", "error": "The list of Azure regions is not available."}),
    ):
        monkeypatch.setattr(vm_meters, "fetch_locations", lambda answer=answer: answer)
        assert vm_meters._regions() == expected


def test_flush_removes_everything(world):
    pipeline, store, answers, _ = world
    answers.append(_page(_item()))
    _step(pipeline)
    pipeline.flush({})
    assert set(store.container().blobs) == {PREFIX + "current.json"}


def test_regions_published_at_the_same_time_are_all_kept(world, monkeypatch):
    pipeline, store, answers, _ = world
    answers += [_page(_item()), _page(_item(armRegionName="northeurope"))]
    read_current, reads = store.read_current, []

    def read_then_lose_the_race():
        current = read_current()
        reads.append(current)
        if len(reads) == 2:
            pipeline.step({"runId": "one", "region": "northeurope"})
        return current

    monkeypatch.setattr(store, "read_current", read_then_lose_the_race)
    _step(pipeline)
    assert set(store.entries()) == {"northeurope", "westeurope"}
