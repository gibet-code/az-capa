"""Storage of public VM meters, one file per region, next to the other Azure reference data."""
from __future__ import annotations

from core import settings
from .published_index_store import PublishedIndexStore

PREFIX = "vm-meters/"


class VmMeterStore(PublishedIndexStore):
    INDEX, VERSION, ENTRIES = PREFIX + "current.json", 1, "regions"
    container_name = staticmethod(settings.azure_reference_data_blob_container_name)
