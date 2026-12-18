"""VM-category selection and evidence projection; no planning interpretation."""
from __future__ import annotations

from datetime import date, datetime

import pyarrow as pa
import pyarrow.compute as pc

SCHEMA_VERSION = 2
TRANSFORM_VERSION = 2
BATCH_ROWS = 8192
SCHEMA = pa.schema([
    pa.field("Date", pa.date32(), nullable=False),
    pa.field("ResourceId", pa.string()),
    pa.field("Quantity", pa.float64()),
    pa.field("UnitOfMeasure", pa.string()),
    pa.field("CostInBillingCurrency", pa.float64(), nullable=False),
    pa.field("BillingCurrency", pa.string(), nullable=False),
    pa.field("PricingModel", pa.string()),
    pa.field("Term", pa.string()),
    pa.field("ChargeType", pa.string()),
    pa.field("AdditionalInfo", pa.string()),
    pa.field("Tags", pa.string()),
])
ALIASES = {
    "Date": ("date", "usagedate"),
    "ResourceId": ("resourceid", "instanceid"),
    "Quantity": ("quantity", "consumedquantity"),
    "UnitOfMeasure": ("unitofmeasure", "unit"),
    "CostInBillingCurrency": ("costinbillingcurrency", "cost"),
    "BillingCurrency": ("billingcurrency", "billingcurrencycode", "currency"),
    "PricingModel": ("pricingmodel",),
    "Term": ("term",),
    "ChargeType": ("chargetype",),
    "MeterCategory": ("metercategory",),
    "AdditionalInfo": ("additionalinfo",),
    "Tags": ("tags",),
}
OPTIONAL_COLUMNS = frozenset({"Term", "AdditionalInfo", "Tags"})


def resolve_columns(names: list[str]) -> dict[str, list[str]]:
    result = {field: [name for name in names if name.lower() in aliases]
              for field, aliases in ALIASES.items()}
    missing = set(ALIASES).difference(OPTIONAL_COLUMNS).difference(
        field for field, columns in result.items() if columns
    )
    if missing:
        raise ValueError(f"Cost Details projection is missing required columns: {', '.join(sorted(missing))}.")
    return result


def _normalize(values, field: pa.Field):
    if pa.types.is_null(values.type):
        return pa.nulls(len(values), type=field.type)
    if pa.types.is_floating(field.type):
        if not (pa.types.is_floating(values.type) or pa.types.is_integer(values.type)
                or pa.types.is_string(values.type)):
            raise ValueError(f"Invalid numeric type for {field.name}.")
        if pa.types.is_string(values.type):
            values = pc.if_else(pc.equal(values, ""), None, values)
        values = pc.cast(values, pa.float64(), safe=True)
        if pc.any(pc.invert(pc.is_finite(values))).as_py():
            raise ValueError(f"Non-finite value in {field.name}.")
        return values
    if pa.types.is_date32(field.type):
        if pa.types.is_date32(values.type):
            return values
        if not pa.types.is_string(values.type):
            raise ValueError("Invalid Date type.")
        parsed = []
        for value in values.to_pylist():
            if value is None:
                parsed.append(None)
                continue
            try:
                parsed.append(date.fromisoformat(value))
            except ValueError:
                parsed.append(datetime.strptime(value, "%m/%d/%Y").date())
        return pa.array(parsed, type=pa.date32())
    if not pa.types.is_string(values.type):
        raise ValueError(f"Invalid string type for {field.name}.")
    if field.name == "ResourceId":
        return pc.utf8_lower(pc.if_else(pc.equal(values, ""), None, values))
    return values


def _column(batch: pa.RecordBatch, columns: dict[str, list[str]], field: pa.Field):
    candidates = columns[field.name]
    values = (_normalize(batch.column(candidates[0]), field) if candidates
              else pa.nulls(batch.num_rows, type=field.type))
    for alias in candidates[1:]:
        if not values.equals(_normalize(batch.column(alias), field)):
            raise ValueError(f"Conflicting Cost Details aliases for {field.name}.")
    return values


def vm_row_mask(batch: pa.RecordBatch, columns: dict[str, list[str]]) -> pa.BooleanArray:
    values = _column(batch, columns, pa.field("MeterCategory", pa.string()))
    return pc.fill_null(pc.equal(values, "Virtual Machines"), False)


def project_batch(batch: pa.RecordBatch, columns: dict[str, list[str]]) -> pa.RecordBatch:
    arrays = []
    for field in SCHEMA:
        values = _column(batch, columns, field)
        if not field.nullable and values.null_count:
            raise ValueError(f"Null value in required field {field.name}.")
        if field.name == "BillingCurrency" and pc.any(pc.equal(pc.utf8_trim_whitespace(values), "")).as_py():
            raise ValueError("Empty BillingCurrency.")
        arrays.append(values)
    return pa.RecordBatch.from_arrays(arrays, schema=SCHEMA)
