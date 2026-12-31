from __future__ import annotations

import io
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from services.price_sheet import PriceSheetPipeline, archive_files
from services.price_sheet_reader import PriceSheetReader
from storage.price_sheet_store import CURRENT, PREFIX, PriceSheetStore
from tests.storage._fake_container import FakeContainer

NOW = datetime(2026, 12, 30, 8, tzinfo=timezone.utc)
EA = {"sourceId": "ea", "displayName": "Contoso", "displayId": "123", "agreementType": "EnterpriseAgreement",
      "scope": "/providers/Microsoft.Billing/billingAccounts/123"}
MCA = {"sourceId": "mca", "displayName": "Fabrikam", "displayId": "P-1", "agreementType": "MicrosoftCustomerAgreement",
       "scope": "/providers/Microsoft.Billing/billingAccounts/a/billingProfiles/P-1"}
EA_CSV = (b"\xef\xbb\xbfEnrollmentNumber,MeterId,Product,UnitOfMeasure,EffectiveStartDate,UnitPrice,Term,PriceType,NewColumn\n"
          b'123,m1,"D4s ""v5"", EU West",100 Hours,12/01/2026 00:00:00,16.3,,Consumption,kept\n')
MCA_CSV = (b"BillingAccountId,MeterId,Product,UnitOfMeasure,EffectiveStartDate,UnitPrice,Term,PriceType\n"
           b"a,m1,D4s,1 Hour,2026-12-01 00:00:00,0.2,,Consumption\n"
           b"a,m1,D4s,1 Hour,2026-11-30 00:00:00,1000,P1Y,ReservedInstance\n")


def _zip(**files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name.replace("__", "."), data)
    return buffer.getvalue()


class Azure:
    """Synthetic Azure answers for the price sheet client."""

    def __init__(self, archive):
        self.archive, self.ea_month, self.requests = archive, "2026-12", []

    def request_report(self, source, month, token, poll_url=None):
        self.requests.append((source["sourceId"], month, poll_url))
        if poll_url is None:
            return {"status": "pending", "pollUrl": "https://management.azure.com/poll", "retryAfter": 10}
        return {"status": "ok", "url": "https://report.blob.core.windows.net/s?sig=secret",
                "bytes": len(self.archive), "etag": '"e"'}

    def download_range(self, url, offset, total, etag=None):
        assert etag == '"e"'
        return {"status": "ok", "etag": etag, "data": self.archive[offset:offset + 64]}


@pytest.fixture
def world(monkeypatch):
    azure = Azure(_zip(sheet_0__csv=EA_CSV, sheet_1__csv=EA_CSV))
    store = PriceSheetStore()
    store._cached_container = FakeContainer()
    sources = SimpleNamespace(get=lambda: {"revision": 1, "sources": world.sources})
    world = SimpleNamespace(azure=azure, store=store, sources=[EA], blobs=store._cached_container.blobs, now=NOW)
    world.pipeline = PriceSheetPipeline(store, sources=sources, check_owner=lambda run_id: None)
    monkeypatch.setattr("services.price_sheet.client.request_report", azure.request_report)
    monkeypatch.setattr("services.price_sheet.client.latest_ea_month",
                        lambda scope, token: {"status": "ok", "month": azure.ea_month})
    monkeypatch.setattr("clients.billing_reports.download_range", azure.download_range)
    monkeypatch.setattr("clients.billing_reports.TRANSFER_BYTES", 64)
    monkeypatch.setattr("services.price_sheet.for_backend_operation", lambda: SimpleNamespace(get_token=lambda: "token"))
    monkeypatch.setattr("services.price_sheet._now", lambda: world.now)
    return world


def _collect(world, unit):
    pipeline = world.pipeline
    report = pipeline.report({"unit": unit})
    while report["status"] == "pending":
        report = pipeline.report({"unit": unit})
    if report["status"] == "unchanged":
        return report
    assert "url" not in report and "sig" not in str(report)
    position = {"offset": 0}
    while not position.get("done"):
        position = pipeline.transfer({"unit": unit, "offset": position["offset"], "etag": position.get("etag")})
    files = len(pipeline.inspect({"unit": unit})["fileBytes"])
    for index in range(files):
        pipeline.convert({"unit": unit, "file": index})
    return pipeline.publish({"unit": unit, "files": files})


def _refresh(world, run_id, trigger="manual"):
    units = world.pipeline.resolve_plan({"runId": run_id, "trigger": trigger})["units"]
    results = [_collect(world, unit) for unit in units]
    cursor = None
    while True:
        swept = world.pipeline.sweep({"runId": run_id, "cursor": cursor})
        cursor = swept["cursor"]
        if swept["done"]:
            return results


def test_full_sheet_is_kept_with_every_row_and_column(world):
    assert _refresh(world, "run") == [{"rows": 2, "month": "2026-12"}]
    reader = PriceSheetReader(world.store)
    [sheet] = reader.sheets()
    assert (sheet.source_id, sheet.month, sheet.rows, sheet.collected_at) == ("ea", "2026-12", 2, NOW)
    rows = [row for batch in reader.batches(sheet) for row in batch.to_pylist()]
    assert rows == [{
        "EnrollmentNumber": "123", "MeterId": "m1", "Product": 'D4s "v5", EU West', "UnitOfMeasure": "100 Hours",
        "EffectiveStartDate": datetime(2026, 12, 1), "UnitPrice": 16.3, "Term": "", "PriceType": "Consumption", "NewColumn": "kept",
    }] * 2
    assert [batch.schema.names for batch in reader.batches(sheet, ["UnitPrice"])] == [["UnitPrice"]] * 2
    # The archive, its signed link and the checkpoints are gone.
    assert {name.removeprefix(PREFIX + "runs/run/ea/") for name in world.blobs} == {
        CURRENT, "manifest.json", "parquet/00000.parquet", "parquet/00001.parquet",
    }


def test_mca_sheet_uses_its_own_columns_and_the_current_month(world):
    world.sources, world.azure.archive = [MCA], _zip(a__csv=MCA_CSV)
    assert _refresh(world, "run") == [{"rows": 2, "month": "2026-12"}]
    assert world.azure.requests[0] == ("mca", "2026-12", None)
    world.azure.archive = _zip(a__csv=EA_CSV)
    with pytest.raises(ValueError, match="agreement type"):
        _refresh(world, "other")
    assert PriceSheetReader(world.store).sheets()[0].rows == 2


def test_scheduled_runs_download_once_a_month_and_manual_runs_always(world):
    _refresh(world, "first", "scheduled")
    count = len(world.azure.requests)
    assert _refresh(world, "daily", "scheduled") == []
    assert len(world.azure.requests) == count
    assert _refresh(world, "manual") == [{"rows": 2, "month": "2026-12"}]
    # A new month whose EA period is not open yet: nothing to download, the sheet stays.
    world.now = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
    count = len(world.azure.requests)
    assert _refresh(world, "early", "scheduled") == [{"status": "unchanged", "month": "2026-12"}]
    assert len(world.azure.requests) == count
    world.azure.ea_month = "2027-01"
    world.azure.archive = _zip(a__csv=EA_CSV.replace(b"12/01/2026", b"01/01/2027"))
    assert _refresh(world, "opened", "scheduled") == [{"rows": 1, "month": "2027-01"}]
    assert [sheet.month for sheet in PriceSheetReader(world.store).sheets()] == ["2027-01"]
    assert not any("/first/" in name or "/manual/" in name for name in world.blobs)


@pytest.mark.parametrize("source,december,january", [
    (EA, EA_CSV, EA_CSV.replace(b"12/01/2026", b"01/01/2027")),
    (MCA, MCA_CSV, MCA_CSV.replace(b"2026-12-01", b"2027-01-01")),
])
def test_previous_month_returned_by_azure_keeps_its_month_and_is_retried(world, source, december, january):
    world.sources, world.now, world.azure.ea_month = [source], datetime(2027, 1, 1, 8, tzinfo=timezone.utc), "2027-01"
    world.azure.archive = _zip(a__csv=december)
    assert [result["month"] for result in _refresh(world, "first", "scheduled")] == ["2026-12"]
    assert [sheet.month for sheet in PriceSheetReader(world.store).sheets()] == ["2026-12"]
    world.azure.archive = _zip(a__csv=january)
    assert [result["month"] for result in _refresh(world, "second", "scheduled")] == ["2027-01"]
    assert _refresh(world, "third", "scheduled") == []


def test_an_older_sheet_never_replaces_a_newer_one(world):
    _refresh(world, "december")
    world.azure.archive = _zip(a__csv=EA_CSV.replace(b"12/01/2026", b"11/01/2026"))
    assert _refresh(world, "manual") == [{"status": "error", "error": "Azure returned an older price sheet, of 2026-11."}]
    [sheet] = PriceSheetReader(world.store).sheets()
    assert (sheet.month, sum(batch.num_rows for batch in PriceSheetReader(world.store).batches(sheet))) == ("2026-12", 2)


def test_a_sheet_without_one_clear_month_is_not_published(world):
    lines = EA_CSV.splitlines(keepends=True)
    for name, data in {
        "two-months": EA_CSV + lines[1].replace(b"12/01/2026", b"11/01/2026"),
        "no-payg": EA_CSV.replace(b"Consumption", b"SavingsPlan"),
        "no-date": EA_CSV.replace(b"12/01/2026 00:00:00", b""),
    }.items():
        world.azure.archive = _zip(a__csv=data)
        with pytest.raises(ValueError, match="month"):
            _refresh(world, name)
    assert PriceSheetReader(world.store).sheets() == []


def test_newly_enabled_source_is_collected_by_the_next_scheduled_run(world):
    _refresh(world, "first", "scheduled")
    world.sources = [EA, MCA]
    units = world.pipeline.resolve_plan({"runId": "next", "trigger": "scheduled"})["units"]
    assert [unit["source"]["sourceId"] for unit in units] == ["mca"]


def test_failure_before_publication_keeps_the_previous_sheet_readable(world):
    _refresh(world, "good")
    world.azure.archive = _zip(a__csv=EA_CSV, b__csv=EA_CSV + b"123,too,few\n")
    with pytest.raises(ValueError, match="invalid record"):
        _refresh(world, "bad")
    while world.pipeline.sweep({"runId": "bad", "cursor": None})["cursor"]:
        pass
    reader = PriceSheetReader(world.store)
    assert sum(batch.num_rows for batch in reader.batches(reader.sheets()[0])) == 2
    assert not any("/bad/" in name for name in world.blobs)


def test_incomplete_or_empty_sheets_are_never_published(world):
    [unit] = world.pipeline.resolve_plan({"runId": "run", "trigger": "manual"})["units"]
    world.store.put_json(unit["prefix"] + "files/00000.json", {"index": 0, "rows": 1, "blob": "b", "bytes": 1})
    with pytest.raises(ValueError, match="missing converted files"):
        world.pipeline.publish({"unit": unit, "files": 2})
    world.azure.archive = _zip(a__csv=EA_CSV.splitlines(keepends=True)[0])
    with pytest.raises(ValueError, match="empty"):
        _refresh(world, "header-only")
    assert PriceSheetReader(world.store).sheets() == []


def test_repeated_conversion_reuses_its_result(world):
    [unit] = world.pipeline.resolve_plan({"runId": "run", "trigger": "manual"})["units"]
    _collect(world, unit)
    with patch.object(world.store, "put_parquet_file", side_effect=AssertionError):
        assert world.pipeline.convert({"unit": unit, "file": 0}) == {"rows": 1}


def test_flush_removes_only_the_selected_sources(world):
    world.sources = [EA]
    _refresh(world, "one")
    world.sources, world.azure.archive = [MCA], _zip(a__csv=MCA_CSV)
    _refresh(world, "two")
    assert [(target["id"], target["label"], target["description"]) for target in world.pipeline.flush_targets()] == [
        ("ea", "Contoso", "123"), ("mca", "Fabrikam", "P-1"),
    ]
    assert world.pipeline.source_data()["mca"]["month"] == "2026-12"
    assert [sheet["id"] for sheet in world.pipeline.status({})["sheets"]] == ["ea", "mca"]
    with pytest.raises(ValueError, match="Unknown"):
        world.pipeline.flush({"runId": "flush", "sourceId": "ea"})
    assert world.pipeline.flush({"runId": "flush", "targets": ["ea"], "cursor": None})["done"]
    assert list(world.pipeline.source_data()) == ["mca"]
    assert not any("/one/" in name for name in world.blobs)
    assert world.pipeline.status({})["hasData"]
    assert world.pipeline.flush({"runId": "flush", "cursor": None})["done"]
    assert set(world.blobs) == {CURRENT}
    assert not world.pipeline.status({})["hasData"]


def test_a_replaced_sheet_is_an_error_for_its_reader_not_fewer_rows(world):
    _refresh(world, "one")
    reader = PriceSheetReader(world.store)
    [sheet] = reader.sheets()
    _refresh(world, "two")
    with pytest.raises(ValueError, match="replaced"):
        list(reader.batches(sheet))


@pytest.mark.parametrize("name", ["../a.csv", "folder/a.csv", "a.exe", "C:a.csv", "a|b.csv"])
def test_unexpected_archive_names_are_refused(name):
    with zipfile.ZipFile(io.BytesIO(_zip(**{name: b"x"}))) as archive, pytest.raises(ValueError, match="unexpected"):
        archive_files(archive)


def test_empty_duplicate_and_linked_archive_entries_are_refused():
    link = zipfile.ZipInfo("link.csv")
    link.external_attr = 0o120777 << 16
    for files in ([], [("a.csv", b"")], [("a.csv", b"x"), ("A.csv", b"y")], [(link, b"/etc/passwd")]):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, data in files:
                archive.writestr(name, data)
        with zipfile.ZipFile(buffer) as archive, pytest.raises(ValueError):
            archive_files(archive)


@pytest.mark.parametrize("operation", ["resolve_plan", "report", "transfer", "inspect", "convert", "publish", "sweep", "flush"])
def test_a_run_that_lost_its_claim_does_nothing(world, operation):
    container = Mock()
    world.store._cached_container = container
    pipeline = PriceSheetPipeline(world.store, sources=Mock(), check_owner=Mock(side_effect=RuntimeError("lost")))
    with pytest.raises(RuntimeError, match="lost"):
        getattr(pipeline, operation)({"runId": "old", "unit": {"runId": "old", "prefix": "p/"}, "file": 0})
    assert not container.mock_calls
