"""Billing CSV files converted to Parquet in bounded memory, whatever their size.

A file is read in blocks that end where a record ends, so a caller can stop after any
block and a later step can resume from that position.
"""
from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Iterable, Iterator
from typing import BinaryIO

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

BLOCK_BYTES = 4 * 1024 * 1024
ROW_GROUP_ROWS = 8192
ROW_GROUP_BYTES = 16 * 1024 * 1024
MAX_RECORD_BYTES = 8 * 1024 * 1024
_MAX_COLUMNS = 512
# Azure writes US dates in some reports and ISO dates in others.
_TIMESTAMPS = ["%m/%d/%Y", "%m/%d/%Y %H:%M:%S", pacsv.ISO8601]


def record_blocks(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Regroup consecutive chunks into blocks of whole records.

    A line break inside quotes belongs to its record. Quotes are doubled when they are
    part of a value, so an odd number of them before a line break means it is quoted.
    """
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        end = buffer.rfind(b"\n") + 1
        quoted = buffer.count(b'"', 0, end) % 2
        while quoted:
            previous = buffer.rfind(b"\n", 0, end - 1) + 1
            quoted ^= buffer.count(b'"', previous, end) % 2
            end = previous
        if end:
            yield buffer[:end]
            buffer = buffer[end:]
        if len(buffer) > MAX_RECORD_BYTES:
            raise ValueError("A billing CSV record exceeds the 8 MiB limit.")
    if buffer.count(b'"') % 2:
        raise ValueError("The billing CSV ends inside a quoted value.")
    if buffer:
        yield buffer


def split_header(block: bytes) -> tuple[list[str], int]:
    """Column names of a file, and the length of the header record in its first block."""
    header = next(record_blocks(io.BytesIO(block)), b"")
    columns = next(csv.reader([header.decode("utf-8-sig")], strict=True), [])
    if (not columns or len(columns) > _MAX_COLUMNS or any(not name.strip() for name in columns)
            or len({name.lower() for name in columns}) != len(columns)):
        raise ValueError("The billing CSV has missing, duplicate or excessive columns.")
    return columns, len(header)


def _reason(error: str, columns: list[str]) -> str:
    """Where a record is invalid. The Arrow error also has its values, which must not be logged."""
    if match := re.search(r"Expected (\d+) columns, got (\d+)", error):
        return f": {match[2]} columns instead of {match[1]}"
    match = re.search(r"In CSV column #(\d+)", error)
    return f" in column {columns[int(match[1])]}" if match and int(match[1]) < len(columns) else ""


def parse_block(block: bytes, columns: list[str], type_of: Callable[[str], pa.DataType]) -> pa.Table:
    """Parse whole records. Empty numbers and dates are null; empty text stays empty."""
    schema = pa.schema([(name, type_of(name)) for name in columns])
    if not block.strip():
        return schema.empty_table()
    # Arrow parses US dates as timestamps only.
    types = {field.name: pa.timestamp("s") if pa.types.is_temporal(field.type) else field.type for field in schema}
    try:
        table = pacsv.read_csv(
            pa.py_buffer(block),
            read_options=pacsv.ReadOptions(column_names=columns, use_threads=False, block_size=max(len(block), 1)),
            parse_options=pacsv.ParseOptions(newlines_in_values=True),
            convert_options=pacsv.ConvertOptions(
                column_types=types, null_values=[""], strings_can_be_null=False, timestamp_parsers=_TIMESTAMPS,
            ),
        ).cast(schema)
    except pa.ArrowInvalid as exc:
        reason = _reason(str(exc), columns)
    else:
        reason = None
    if reason is not None:
        # Raised here, so that the Arrow error isn't attached to it.
        raise ValueError(f"The billing CSV has an invalid record{reason}.")
    for field in schema:
        if pa.types.is_floating(field.type) and pc.all(pc.is_finite(table.column(field.name))).as_py() is False:
            raise ValueError(f"Billing CSV column {field.name} has a non-finite value.")
    return table


class ParquetFileWriter:
    """Write tables to one file, in row groups bounded by rows and bytes."""

    def __init__(self, stream: BinaryIO, *, row_group_rows: int = ROW_GROUP_ROWS,
                 row_group_bytes: int = ROW_GROUP_BYTES) -> None:
        self._stream = stream
        self._limit_rows, self._limit_bytes = row_group_rows, row_group_bytes
        self._writer: pq.ParquetWriter | None = None
        self._pending: list[pa.Table] = []
        self.rows = 0

    @property
    def bytes_written(self) -> int:
        return self._stream.tell()

    def write(self, table: pa.Table) -> None:
        if self._writer is None:
            self._writer = pq.ParquetWriter(self._stream, table.schema, compression="snappy", write_statistics=True)
        self.rows += table.num_rows
        self._pending.append(table)
        waiting = pa.concat_tables(self._pending)
        while waiting.num_rows >= self._limit_rows:
            self._writer.write_table(waiting.slice(0, self._limit_rows))
            waiting = waiting.slice(self._limit_rows)
        if waiting.num_rows and waiting.nbytes >= self._limit_bytes:
            self._writer.write_table(waiting)
            waiting = waiting.slice(waiting.num_rows)
        self._pending = [waiting] if waiting.num_rows else []

    def __enter__(self) -> ParquetFileWriter:
        return self

    def __exit__(self, exc_type, *_exc) -> None:
        if self._writer is None:
            return
        try:
            if exc_type is None and self._pending:
                self._writer.write_table(self._pending[0])
        finally:
            self._pending = []
            self._writer.close()
