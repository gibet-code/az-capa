from __future__ import annotations

from datetime import datetime, timezone

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from azure.core.exceptions import ResourceNotFoundError

from services import price_sheet_projection as projection
from services.price_sheet_projection import PriceSheetProjectionPipeline, project
from services.price_sheet_reader import PriceSheet
from services.vm_price_reader import VmPrice, VmPriceReader
from storage.vm_price_store import PREFIX, VmPriceStore
from tests.storage._fake_container import FakeContainer

EA, MCA = "EnterpriseAgreement", "MicrosoftCustomerAgreement"
DECEMBER = datetime(2026, 12, 1)
COLUMNS = {
    EA: ["MeterCategory", "MeterId", "PriceType", "Term", "UnitOfMeasure", "UnitPrice", "EffectiveStartDate",
         "OfferId", "CurrencyCode", "IncludedQuantity"],
    MCA: ["meterCategory", "meterId", "priceType", "term", "unitOfMeasure", "unitPrice", "effectiveStartDate",
          "productOrderName", "currency", "tierMinimumUnits"],
}


def _row(price, kind="Consumption", term="", *, meter="M1", unit="1 Hour", start=DECEMBER, offer="MS-AZR-0017P",
         currency="EUR", quantity=0.0, category="Virtual Machines"):
    offer = "" if kind == "ReservedInstance" else offer
    return [category, meter, kind, term, unit, price, start, offer, currency, quantity]


def _batch(rows, agreement=EA):
    types = [pa.string()] * 5 + [pa.float64(), pa.timestamp("ms"), pa.string(), pa.string(), pa.float64()]
    return pa.record_batch([pa.array(values, kind) for values, kind in zip(zip(*rows), types)], COLUMNS[agreement])


def _prices(*rows, agreement=EA):
    return {row.pop("MeterId"): row for row in project([_batch(rows, agreement)], agreement).to_pylist()}


@pytest.mark.parametrize("agreement,offer,dev_test", [
    (EA, "MS-AZR-0017P", "MS-AZR-0148P"), (MCA, "Azure plan", "Azure plan for DevTest"),
])
def test_five_hourly_prices_use_units_and_terms_and_ignore_other_rows(agreement, offer, dev_test):
    assert _prices(
        _row(20.0, unit="100 Hours", offer=offer), _row(0.15, "SavingsPlan", "P1Y", offer=offer),
        _row(1.2, "SavingsPlan", "P3Y", unit="10 Hours", offer=offer),
        _row(1051.2, "ReservedInstance", "P1Y"), _row(2628.0, "ReservedInstance", "P3Y"),
        _row(9.0, offer=dev_test), _row(9.0, "SavingsPlan", "P1Y", offer=dev_test),
        _row(9.0, "ReservedInstance", "P5Y"), _row(9.0, "FlexPlan", offer=offer),
        _row(9.0, meter="disk", category="Storage", offer=offer), agreement=agreement,
    ) == {"m1": {"Currency": "EUR", "payg": pytest.approx(.2), "sp1y": pytest.approx(.15), "sp3y": pytest.approx(.12),
                 "ri1y": pytest.approx(.12), "ri3y": pytest.approx(.1)}}


def test_first_price_of_the_month_is_kept_and_a_reservation_can_start_later():
    prices = _prices(
        _row(.3, start=datetime(2026, 12, 15)), _row(.2), _row(8760.0, "ReservedInstance", "P1Y", start=datetime(2026, 12, 20)),
    )["m1"]
    assert (prices["payg"], prices["ri1y"]) == (.2, 1.0)


def test_repeated_prices_count_once_and_doubtful_ones_give_no_price():
    prices = _prices(
        _row(.3), _row(3.0, unit="10 Hours"), _row(30.0, unit="100 Hours"),
        _row(.2, "SavingsPlan", "P1Y"), _row(.1, "SavingsPlan", "P1Y"),
        _row(.2, "SavingsPlan", "P3Y"), _row(.2, "SavingsPlan", "P3Y", quantity=5.0),
        _row(.3, meter="month", unit="1 GB/Month"), _row(.3, meter="zero", unit="0 Hours"), _row(0.0, meter="free"), _row(None, meter="empty"),
        _row(.1, meter="mixed"), _row(.1, "SavingsPlan", "P1Y", meter="mixed", currency="USD"),
        _row(.1, meter="undated", start=None),
    )
    assert list(prices) == ["m1"]
    assert prices["m1"]["payg"] == pytest.approx(.3)
    assert prices["m1"]["sp1y"] is None and prices["m1"]["sp3y"] is None


class Sheets:
    def __init__(self):
        self.sheet = PriceSheet("ea", "Contoso", EA, "2026-12", datetime(2026, 12, 30, tzinfo=timezone.utc), 1, "runs/one/")
        self.rows, self.names = [_row(.2)], None

    def sheets(self):
        return [self.sheet] if self.sheet else []

    def columns(self, sheet):
        return self.names or COLUMNS[EA]

    def batches(self, sheet, columns):
        return iter([_batch(self.rows)])


@pytest.fixture
def world():
    store = VmPriceStore()
    store._cached_container = FakeContainer()
    sheets = Sheets()
    return PriceSheetProjectionPipeline(store, sheets, check_owner=lambda run_id: None), sheets, store


def _refresh(pipeline, run_id):
    units = pipeline.resolve_plan({"runId": run_id})["units"]
    results = [pipeline.build(unit) for unit in units]
    pipeline.cleanup({"runId": run_id})
    return results


def _new_sheet(sheets, month, generation):
    sheets.sheet = PriceSheet("ea", "Contoso", EA, month, datetime(2027, 1, 2, tzinfo=timezone.utc), 1, generation)


def test_projection_runs_only_for_a_new_sheet_or_new_rules(world, monkeypatch):
    pipeline, sheets, store = world
    assert _refresh(pipeline, "one") == [{"month": "2026-12", "meters": 1}]
    assert _refresh(pipeline, "two") == []
    monkeypatch.setattr(projection, "RULES_VERSION", 2)
    assert len(_refresh(pipeline, "three")) == 1
    _new_sheet(sheets, "2027-01", "runs/two/")
    assert _refresh(pipeline, "four") == [{"month": "2027-01", "meters": 1}]
    assert set(store.container().blobs) == {PREFIX + "current.json", PREFIX + "ea/four.parquet"}


def test_failed_projection_keeps_the_previous_month_with_its_own_dates(world):
    pipeline, sheets, store = world
    _refresh(pipeline, "one")
    _new_sheet(sheets, "2027-01", "runs/two/")
    for rows, names, message in (([_row(.2, category="Storage")], None, "no usable VM price"),
                                 ([_row(.3)], COLUMNS[EA][:-1], "IncludedQuantity")):
        sheets.rows, sheets.names = rows, names
        with pytest.raises(ValueError, match=message):
            _refresh(pipeline, "bad")
    prices = VmPriceReader(store).read({"ea", "other"}, {"M1", "unknown"})
    assert prices.get("ea", "M1") == VmPrice("EUR", .2, None, None, None, None)
    assert prices.get("ea", "unknown") is None
    assert (prices.sources["ea"].month, prices.sources["ea"].collected_at.day) == ("2026-12", 30)
    assert prices.missing_sources == {"other"}


def test_a_projection_that_lost_its_lock_publishes_nothing(world):
    pipeline, sheets, store = world
    _refresh(pipeline, "one")
    before = dict(store.container().blobs)
    _new_sheet(sheets, "2027-01", "runs/two/")
    [unit] = pipeline.resolve_plan({"runId": "two"})["units"]
    checks = []

    def lost_while_reading(run_id):
        checks.append(run_id)
        if len(checks) > 1:
            raise RuntimeError("Another run owns this operation.")

    pipeline._check_owner = lost_while_reading
    with pytest.raises(RuntimeError, match="Another run"):
        pipeline.build(unit)
    with pytest.raises(RuntimeError, match="Another run"):
        pipeline.flush({"runId": "two"})
    assert store.container().blobs == before


def test_flush_and_removed_sheets_are_independent(world):
    pipeline, sheets, store = world
    _refresh(pipeline, "one")
    sheet, sheets.sheet = sheets.sheet, None
    assert _refresh(pipeline, "two") == []
    assert VmPriceReader(store).read({"ea"}, {"m1"}).prices
    pipeline.flush({"runId": "flush"})
    assert set(store.container().blobs) == {PREFIX + "current.json"}
    assert VmPriceReader(store).read({"ea"}, {"m1"}).missing_sources == {"ea"}
    sheets.sheet = sheet
    assert len(_refresh(pipeline, "three")) == 1


def test_reader_follows_a_file_replaced_after_its_index_was_read(world, monkeypatch):
    pipeline, sheets, store = world
    _refresh(pipeline, "one")
    opened = []
    original = store.open_parquet

    def replaced_once(name, renew):
        opened.append(name)
        if len(opened) == 1:
            _new_sheet(sheets, "2027-01", "runs/two/")
            monkeypatch.setattr(store, "open_parquet", original)
            _refresh(pipeline, "two")
            raise ResourceNotFoundError()
        return original(name, renew)

    monkeypatch.setattr(store, "open_parquet", replaced_once)
    assert VmPriceReader(store).read({"ea"}, {"m1"}).sources["ea"].month == "2027-01"


def test_stored_file_has_one_row_per_meter(world):
    pipeline, _, store = world
    _refresh(pipeline, "one")
    stored = pq.read_table(pa.BufferReader(store.container().blobs[PREFIX + "ea/one.parquet"]))
    assert stored.schema.names == ["MeterId", "Currency", "payg", "ri1y", "ri3y", "sp1y", "sp3y"]
