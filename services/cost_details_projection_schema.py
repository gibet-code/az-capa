"""VM-category selection and evidence projection; no planning interpretation."""
from __future__ import annotations

import json
from datetime import date, datetime

import pyarrow as pa
import pyarrow.compute as pc

SCHEMA_VERSION = 2
TRANSFORM_VERSION = 2
BATCH_ROWS = 8192
NATIVE_SCHEMA = pa.schema([
    pa.field("Date", pa.date32(), nullable=False),
    pa.field("ResourceId", pa.string()),
    pa.field("Quantity", pa.float64()),
    pa.field("UnitOfMeasure", pa.string()),
    pa.field("CostInBillingCurrency", pa.float64(), nullable=False),
    pa.field("BillingCurrency", pa.string(), nullable=False),
    pa.field("PricingCurrency", pa.string()),
    pa.field("ExchangeRate", pa.float64()),
    pa.field("PricingModel", pa.string()),
    pa.field("Term", pa.string()),
    pa.field("ChargeType", pa.string()),
    pa.field("AdditionalInfo", pa.string()),
    pa.field("Tags", pa.string()),
])
# Literal values only: matching them to an owner remains a consumer decision.
EVIDENCE_KEYS = {
    "Tags": {
        "aks-managed-poolname": "AksPoolName",
        "aks-managed-cluster-name": "AksClusterName",
        "aks-managed-cluster-rg": "AksClusterResourceGroup",
    },
    "AdditionalInfo": {"vmname": "VmName", "servicetype": "VmSize"},
}
SCHEMA = pa.schema([
    *NATIVE_SCHEMA,
    *(pa.field(name, pa.string()) for keys in EVIDENCE_KEYS.values() for name in keys.values()),
    # Comma-separated evidence fields whose native text holds several values.
    pa.field("EvidenceConflicts", pa.string()),
])
ALIASES = {
    "Date": ("date", "usagedate"),
    "ResourceId": ("resourceid", "instanceid"),
    "Quantity": ("quantity", "consumedquantity"),
    "UnitOfMeasure": ("unitofmeasure", "unit"),
    "CostInBillingCurrency": ("costinbillingcurrency", "cost"),
    "BillingCurrency": ("billingcurrency", "billingcurrencycode", "currency"),
    "PricingCurrency": ("pricingcurrency",),
    "ExchangeRate": ("exchangeratepricingtobilling",),
    "PricingModel": ("pricingmodel",),
    "Term": ("term",),
    "ChargeType": ("chargetype",),
    "MeterCategory": ("metercategory",),
    "AdditionalInfo": ("additionalinfo",),
    "Tags": ("tags",),
}
OPTIONAL_COLUMNS = frozenset({"PricingCurrency", "ExchangeRate", "Term", "AdditionalInfo", "Tags"})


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
    for field in NATIVE_SCHEMA:
        values = _column(batch, columns, field)
        if not field.nullable and values.null_count:
            raise ValueError(f"Null value in required field {field.name}.")
        if field.name == "BillingCurrency" and pc.any(pc.equal(pc.utf8_trim_whitespace(values), "")).as_py():
            raise ValueError("Empty BillingCurrency.")
        arrays.append(values)
    return pa.RecordBatch.from_arrays(arrays, schema=NATIVE_SCHEMA)


def _parse_evidence(raw: str, keys: dict[str, str]) -> dict[str, set[str]]:
    """Collect every value per key, so duplicates conflict instead of last-key wins.

    EA exports omit the outer braces of Tags; both forms are the same evidence.
    """
    # An escaped key could hide from the text search, so only then parse regardless.
    if "\\" not in raw:
        lowered = raw.lower()
        if not any(key in lowered for key in keys):
            return {}
    raw = raw.strip()
    if not raw.startswith("{"):
        raw = "{" + raw + "}"
    try:
        pairs = json.loads(raw, object_pairs_hook=lambda pairs: pairs)
    except ValueError:
        return {}
    result: dict[str, set[str]] = {}
    for key, value in pairs:
        name = keys.get(key.strip().lower())
        if name:
            result.setdefault(name, set()).add(value.strip().lower() if isinstance(value, str) else "")
    return result


def extract_evidence(batch: pa.RecordBatch) -> pa.RecordBatch:
    """Add normalized evidence columns to selected native rows; native text is kept."""
    columns: dict[str, pa.Array] = {}
    conflicts = [""] * batch.num_rows
    for source, keys in EVIDENCE_KEYS.items():
        encoded = batch.column(source).dictionary_encode()
        parsed = [_parse_evidence(raw, keys) for raw in encoded.dictionary.to_pylist()]
        for name in keys.values():
            values = [evidence.get(name, ()) for evidence in parsed]
            columns[name] = pa.array(
                [next(iter(value)) if len(value) == 1 else None for value in values], pa.string(),
            ).take(encoded.indices)
        conflicting = [",".join(name for name in keys.values() if len(evidence.get(name, ())) > 1)
                       for evidence in parsed]
        if any(conflicting):
            for row, index in enumerate(encoded.indices.to_pylist()):
                if index is not None and conflicting[index]:
                    conflicts[row] = ",".join(filter(None, (conflicts[row], conflicting[index])))
    columns["EvidenceConflicts"] = pa.array([value or None for value in conflicts], pa.string())
    return pa.RecordBatch.from_arrays(
        [*batch.columns, *(columns[name] for name in SCHEMA.names[len(NATIVE_SCHEMA):])], schema=SCHEMA,
    )
