from __future__ import annotations

import io
import traceback
from datetime import date, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from services import billing_csv


def _type(name):
    return {"Day": pa.date32(), "At": pa.timestamp("s"), "Price": pa.float64()}.get(name, pa.string())


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
def test_blocks_end_with_a_record_wherever_the_chunks_are_cut(size):
    records = [b'1,"a\nb ""quoted""\n",x\n', "2,caf\u00e9,y\n".encode(), b'3,"""\n""",z\r\n', b"4,last,w"]
    raw = b"".join(records)
    blocks = list(billing_csv.record_blocks(raw[index:index + size] for index in range(0, len(raw), size)))
    assert b"".join(blocks) == raw
    ends = {sum(map(len, records[:count + 1])) for count in range(len(records))}
    position = 0
    for block in blocks:
        position += len(block)
        assert position in ends


def test_a_record_without_end_is_bounded(monkeypatch):
    monkeypatch.setattr("services.billing_csv.MAX_RECORD_BYTES", 10)
    with pytest.raises(ValueError, match="limit"):
        list(billing_csv.record_blocks([b"123456", b"789012"]))


def test_header_accepts_a_bom_and_quoted_names():
    columns, size = billing_csv.split_header(b'\xef\xbb\xbf"Day","Price, net"\n2026-11-01,1\n')
    assert columns == ["Day", "Price, net"]
    assert size == len(b'\xef\xbb\xbf"Day","Price, net"\n')
    for header in (b"", b"a,,b\n", b"a,A\n"):
        with pytest.raises(ValueError, match="columns"):
            billing_csv.split_header(header)


def test_values_are_typed_and_empty_text_is_not_a_missing_value():
    table = billing_csv.parse_block(
        b"11/30/2026,12/31/2026 23:59:59,1e-07,\n2026-12-01,2026-12-01 00:00:00,,NaN\n\n",
        ["Day", "At", "Price", "Text"], _type,
    )
    assert table.to_pylist() == [
        {"Day": date(2026, 11, 30), "At": datetime(2026, 12, 31, 23, 59, 59), "Price": 1e-07, "Text": ""},
        {"Day": date(2026, 12, 1), "At": datetime(2026, 12, 1), "Price": None, "Text": "NaN"},
    ]
    assert billing_csv.parse_block(b"\n", ["Day"], _type).num_rows == 0


@pytest.mark.parametrize("record,reason", [
    (b"2026-12-01,secret-id", "an invalid record: 2 columns instead of 3."),
    (b"2026-12-01,secret-id,secret-price", "an invalid record in column Price."),
    (b"secret-day,secret-id,1", "an invalid record in column Day."),
])
def test_an_invalid_record_is_located_without_its_values(record, reason):
    with pytest.raises(ValueError) as error:
        billing_csv.parse_block(b"2026-12-01,a,1\n" + record + b"\n", ["Day", "Text", "Price"], _type)
    assert str(error.value).endswith(reason)
    assert "secret" not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("group_bytes,groups", [(16 * 1024**2, [4, 4, 1]), (1, [3, 3, 3])])
def test_row_groups_are_bounded_by_rows_and_bytes(group_bytes, groups):
    stream = io.BytesIO()
    with billing_csv.ParquetFileWriter(stream, row_group_rows=4, row_group_bytes=group_bytes) as writer:
        for start in range(0, 9, 3):
            writer.write(pa.table({"n": list(range(start, start + 3))}))
    file = pq.ParquetFile(stream)
    assert [file.metadata.row_group(index).num_rows for index in range(file.num_row_groups)] == groups
    assert file.read().column("n").to_pylist() == list(range(9))
    assert writer.rows == 9
